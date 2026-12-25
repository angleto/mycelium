"""Capability-token service: mint / authenticate / spend / revoke.

See ``models/capability_token.py`` and migration 0038. A capability
token is an ephemeral, single-use, resource-scoped bearer credential:
unlike an :class:`~mycelium_core.models.agent_token.AgentToken` it grants
exactly one ``action`` on one resource, and a single-use one is spent by
its redemption, in the transaction of the work it guards. Minted by an
already-authenticated principal (a member of the org); the raw value is
returned once and only its SHA-256 digest is stored.

Raw format: ``mycelium_cap_<43 url-safe chars>`` -- a discriminator prefix
the verifier branches on (so a capability token never reaches the JWT /
agent-token paths) plus ``secrets.token_urlsafe(32)``.
"""

from __future__ import annotations

import datetime
import hashlib
import secrets
import uuid
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import admin_session, deadline, disarm_needs_worker
from mycelium_core.errors import AuthError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.capability_token import CapabilityToken
from mycelium_core.models.membership import Role
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import audit
from mycelium_core.services.agent_tokens import assistant_scope_from_column
from mycelium_core.services.rbac import require_role

# Discriminator prefix. Distinct from ``mycelium_at_`` (agent tokens) so the
# verifier can branch on the credential kind before any JWT decode.
RAW_PREFIX: str = "mycelium_cap_"
_RAW_ENTROPY_BYTES: int = 32
_PREFIX_CHARS: int = 16
# Short by design: a capability token is handed out for one imminent
# operation, not stored. Five minutes covers a stream + a retry.
DEFAULT_TTL_SECONDS: int = 300

#: The ceiling on a capability's lifetime, in seconds. One hour, the number
#: the REST request schema already bounded to; stated here so both surfaces
#: share it instead of one enforcing it and the other not (task 1428a184).
#: A capability authenticates on a branch carrying no assistant scope, so its
#: lifetime is the only thing limiting what a leaked one can still do.
MAX_TTL_SECONDS: int = 3600

# Capability kinds. Named constants so the minting tool, the verifier
# scope-check, and the tests all agree on the exact strings.
#
# 1. note_part_body:write -- single-use, resource = one note_part: the
#    token-free part-body stream, consumed on first successful write.
# 2. attachment:read -- multi-use within the TTL, resource = the PARENT
#    (a note or task): downloads ANY attachment of that parent until the
#    token expires. NOT consumed (a download is idempotent and an agent
#    usually fetches several files in a row), so the short TTL is the
#    only bound.
ACTION_NOTE_PART_BODY_WRITE = "note_part_body:write"
RESOURCE_NOTE_PART = "note_part"
ACTION_ATTACHMENT_READ = "attachment:read"
RESOURCE_NOTE = "note"
RESOURCE_TASK = "task"
RESOURCE_PROJECT = "project"

# Symmetric block surface (token-free upload / download / patch over MCP).
# The literal scheme stays "<resource>:<verb>" so the verifier keeps its
# one-line `action == ... and resource_kind == ...` triple-check and a
# token can never be replayed across resources. All literals fit the
# action String(64) / resource_kind String(32) columns (migration 0038),
# so NO migration is needed.
#
# Scope semantics:
# - attachment write is PARENT-scoped (resource_id = note/task id), like
#   attachment read; single-use.
# - the three text blocks are EXACT-resource-scoped (resource_id = the
#   part / task / annotation id). All three verbs are single-use: read is
#   consumed by the download that serves it (since 2026-11-27: its token sits
#   in the conversation that ran the curl, and multi-use left it a working key
#   for the rest of the TTL), write and patch on the first successful write.
ACTION_ATTACHMENT_WRITE = "attachment:write"

# A person's methods (task b2b4f38b), each on one project: the files its notes
# make, and the building of a release from them. Single-use.
ACTION_METHODS_EXPORT = "methods:export"
ACTION_METHODS_BUILD = "methods:build"

ACTION_NOTE_PART_BODY_READ = "note_part_body:read"
ACTION_NOTE_PART_BODY_PATCH = "note_part_body:patch"

ACTION_TASK_DESCRIPTION_READ = "task_description:read"
ACTION_TASK_DESCRIPTION_WRITE = "task_description:write"
ACTION_TASK_DESCRIPTION_PATCH = "task_description:patch"

ACTION_ANNOTATION_BODY_READ = "annotation_body:read"
ACTION_ANNOTATION_BODY_WRITE = "annotation_body:write"
ACTION_ANNOTATION_BODY_PATCH = "annotation_body:patch"

# The annotation (comment / suggestion) row is its own resource kind so a
# body token cannot be confused with the note_part / task it hangs off.
RESOURCE_ANNOTATION = "annotation"

# A text block is one of the three patch/read/write targets, addressed by
# (kind, verb). One mapping so HTTP mint, MCP tools and the deps agree.
TEXT_BLOCK_KINDS = ("note_part", "task_description", "annotation")
TEXT_BLOCK_VERBS = ("read", "write", "patch")

_TEXT_BLOCK_ACTIONS: dict[tuple[str, str], str] = {
    ("note_part", "read"): ACTION_NOTE_PART_BODY_READ,
    ("note_part", "write"): ACTION_NOTE_PART_BODY_WRITE,
    ("note_part", "patch"): ACTION_NOTE_PART_BODY_PATCH,
    ("task_description", "read"): ACTION_TASK_DESCRIPTION_READ,
    ("task_description", "write"): ACTION_TASK_DESCRIPTION_WRITE,
    ("task_description", "patch"): ACTION_TASK_DESCRIPTION_PATCH,
    ("annotation", "read"): ACTION_ANNOTATION_BODY_READ,
    ("annotation", "write"): ACTION_ANNOTATION_BODY_WRITE,
    ("annotation", "patch"): ACTION_ANNOTATION_BODY_PATCH,
}

# The resource_kind a text-block token is scoped to, per kind. note_part
# -> RESOURCE_NOTE_PART (part id); task_description -> RESOURCE_TASK (task
# id); annotation -> RESOURCE_ANNOTATION (annotation id).
TEXT_BLOCK_RESOURCE_KIND: dict[str, str] = {
    "note_part": RESOURCE_NOTE_PART,
    "task_description": RESOURCE_TASK,
    "annotation": RESOURCE_ANNOTATION,
}


def text_block_action(kind: str, verb: str) -> str:
    """Map a (kind, verb) pair to its capability action literal. Raises
    ValueError on an unknown pair so the HTTP/MCP mint surfaces fail loud
    rather than mint a token no dep will ever accept."""
    try:
        return _TEXT_BLOCK_ACTIONS[(kind, verb)]
    except KeyError:
        raise ValueError(
            f"unknown text block (kind={kind!r}, verb={verb!r}); "
            f"kind in {TEXT_BLOCK_KINDS}, verb in {TEXT_BLOCK_VERBS}"
        ) from None


def text_block_resource_kind(kind: str) -> str:
    """Map a text-block kind to the capability resource_kind it scopes to."""
    try:
        return TEXT_BLOCK_RESOURCE_KIND[kind]
    except KeyError:
        raise ValueError(
            f"unknown text block kind={kind!r}; expected one of {TEXT_BLOCK_KINDS}"
        ) from None


def _hash(raw: str) -> bytes:
    return hashlib.sha256(raw.encode("utf-8")).digest()


def _generate_raw() -> str:
    return f"{RAW_PREFIX}{secrets.token_urlsafe(_RAW_ENTROPY_BYTES)}"


def is_capability_token(raw: str) -> bool:
    """True iff the bearer looks like a capability token (cheap prefix
    pre-check, same idea as ``agent_tokens.is_agent_token``)."""
    return raw.startswith(RAW_PREFIX)


@dataclass(frozen=True, slots=True)
class MintResult:
    token_id: uuid.UUID
    # The raw value, returned exactly once; the DB holds only the hash.
    raw: str
    expires_at: datetime.datetime


@dataclass(frozen=True, slots=True)
class AuthenticatedCapability:
    token_id: uuid.UUID
    user_id: uuid.UUID
    org_id: uuid.UUID
    action: str
    resource_kind: str
    resource_id: uuid.UUID
    # Whether an agent credential minted the grant. Its LIVENESS is already
    # decided by the time this object exists (``capability_usable``, migration
    # 0117); what is left for the caller is the route, which only the
    # app-level gate knows, so the minter's scope rides along.
    minted_by_agent: bool = False
    # The minter's assistant scope, or None when no assistant stands behind
    # the grant (a person's, or a bare token's). Same reading as
    # ``agent_tokens.authenticate``: None is no per-route restriction, a list
    # restricts, a malformed column is the empty list.
    minter_scope: list[str] | None = None


async def mint(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    action: str,
    resource_kind: str,
    resource_id: uuid.UUID,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> MintResult:
    """Mint a single-use capability token scoped to ``action`` on
    ``resource_kind`` / ``resource_id``.

    Member-gated: the caller must be entitled to act in the workspace
    (the same floor the guarded write enforces, so minting grants no
    capability the caller did not already hold). Runs inside the
    caller's tenant session, so the INSERT is RLS-checked against the
    current org."""
    await require_role(session, org_id, actor_id, Role.member)
    # The ceiling lives HERE, not on one surface's request schema. It used
    # to live only on the REST body (``ge=1, le=3600``), so the MCP twins
    # -- which call this function directly -- could mint a credential with
    # an arbitrary lifetime: a year, a decade. The two surfaces mint the
    # same kind of token, so they get the same bound, and a bound written
    # once cannot be the two different numbers two schemas drift into.
    #
    # Clamped rather than refused, deliberately: a caller asking for more
    # than the ceiling wants a long-lived grant and is told, by the
    # ``expires_at`` it gets back, that it did not get one. Refusing would
    # add an error path to a call whose result already carries the answer.
    if ttl_seconds <= 0:
        ttl_seconds = DEFAULT_TTL_SECONDS
    ttl_seconds = min(ttl_seconds, MAX_TTL_SECONDS)
    raw = _generate_raw()
    # On the database's clock, because the database is what compares it.
    expires_at = await deadline(session, datetime.timedelta(seconds=ttl_seconds))
    # Which CREDENTIAL is minting, and when, are not set here: the database
    # writes both (``capability_tokens_born_usable``, migration 0117) from
    # the actor the session published, because they are the terms the
    # liveness rule compares and the statement that inserts must not choose
    # them. A lookup here, under the session's row-level security, could not
    # see an account-wide credential acting outside its home workspace and
    # wrote its grant as the person's.
    row = CapabilityToken(
        org_id=org_id,
        user_id=actor_id,
        token_hash=_hash(raw),
        prefix=raw[:_PREFIX_CHARS],
        action=action,
        resource_kind=resource_kind,
        resource_id=resource_id,
        expires_at=expires_at,
    )
    session.add(row)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="capability_token",
        entity_id=row.id,
        action="mint",
        diff={"action": action, "resource_kind": resource_kind, "resource_id": str(resource_id)},
    )
    return MintResult(token_id=row.id, raw=raw, expires_at=expires_at)


async def authenticate(
    raw: str,
    *,
    session: AsyncSession | None = None,
) -> AuthenticatedCapability | None:
    """Resolve a raw capability token to its principal + resource
    constraint, or ``None`` if it is not usable: unknown, expired, consumed,
    revoked, or the authority that minted it has not been live without a
    break since the mint (the person active and a member above guest, the
    minting agent credential unrevoked, unexpired and its assistant active;
    ``capability_usable``, migration 0117).

    Does NOT spend: a single-use redemption spends with :func:`spend`, in
    the transaction of the work it guards. The SECURITY DEFINER
    ``authenticate_capability_token`` crosses the tenant boundary for the
    lookup."""
    if not is_capability_token(raw):
        return None
    token_hash = _hash(raw)
    if session is not None:
        return await _call_authenticate_fn(session, token_hash)
    async with admin_session() as s:
        return await _call_authenticate_fn(s, token_hash)


async def _call_authenticate_fn(
    session: AsyncSession, token_hash: bytes
) -> AuthenticatedCapability | None:
    result = await session.execute(
        text(
            "SELECT out_token_id, out_user_id, out_org_id, out_action, "
            "out_resource_kind, out_resource_id, out_minted_by_agent, "
            "out_minter_assistant_scope "
            "FROM authenticate_capability_token(:h)"
        ),
        {"h": token_hash},
    )
    row = result.first()
    if row is None or row[0] is None:
        return None
    return AuthenticatedCapability(
        token_id=row[0],
        user_id=row[1],
        org_id=row[2],
        action=row[3],
        resource_kind=row[4],
        resource_id=row[5],
        minted_by_agent=bool(row[6]),
        minter_scope=assistant_scope_from_column(row[7]),
    )


async def arm_worker(session: AsyncSession, *, principal: AuthenticatedCapability) -> None:
    """Write the redemption as the worker that minted the capability.

    A capability is a minting session's act carried out by whoever holds
    the URL: the agent hands it to a shell, the shell writes. The worker of
    the minting call is on the row (stamped by the database, migration
    0079), and it is declared here with the rule every other door applies
    (``agent_workers.declare``), matched against the agent token that minted
    it rather than the capability, which no worker was opened by. A worker
    closed since is refused like a closed worker anywhere else.

    A capability minted with no worker writes with none, and one minted by
    a model's credential with none is then refused on a task like the model
    would have been (``task.write.needs_worker``); one minted by a person is
    the person's delegation, and is not asked for a worker it could not
    have."""
    row = (
        await session.execute(
            select(
                CapabilityToken.worker_id,
                CapabilityToken.minted_by_agent_token_id,
                CapabilityToken.minted_by_agent,
            ).where(CapabilityToken.id == principal.token_id)
        )
    ).one_or_none()
    if row is None:
        return
    worker_id, minted_by, by_agent = row
    if worker_id is not None and minted_by is not None:
        await workers_svc.declare(
            session,
            org_id=principal.org_id,
            actor_id=principal.user_id,
            worker_id=worker_id,
            delegated_by_token_id=minted_by,
        )
    elif not by_agent:
        await disarm_needs_worker(session)


async def spend(session: AsyncSession, *, token_id: uuid.UUID) -> None:
    """Spend a single-use capability in the caller's transaction, or raise.

    Called by the redemption itself, BEFORE the work, in the transaction the
    work runs in, so the two commit or roll back together: an error halfway
    (a stale version, a diff that does not apply, a failed upload) leaves
    the token unspent for the retry, and no effect can commit without the
    spend having succeeded. There is no result to discard: a token that
    could not be spent raises ``capability_token.invalid``, which aborts the
    request before it does anything. Returning a bool, as ``consume`` did,
    let the buffered uploads and the text-block writes write first and ignore
    that the spend had failed, so concurrent uses of one token all landed
    (task e80237da).

    The database decides it, in one statement: an UPDATE conditioned on the
    row being usable (``capability_usable``, migration 0117: unconsumed,
    unrevoked, unexpired, its authority live since the mint) and RETURNING
    the row it spent. Revocation, expiry and authority are read again here,
    not only at authentication, because each can change between the two;
    the predicate takes the ROW, so when a concurrent transaction has just
    spent it the re-check runs on the version that transaction wrote.

    A row another transaction holds is SKIPPED rather than waited on, so a
    second use arriving while the first is still in flight is refused at
    once: a replay in parallel cannot park a database connection for the
    length of a slow upload (ADR-0087). The price is that such a second use
    is refused even if the first later fails; the token is then still
    valid, and the caller retries."""
    spent = (
        await session.execute(
            text(
                "UPDATE capability_tokens c SET consumed_at = now(), updated_at = now() "
                "WHERE c.id = (SELECT id FROM capability_tokens WHERE id = :id "
                "FOR UPDATE SKIP LOCKED) "
                "AND capability_usable(c) "
                "RETURNING c.id"
            ),
            {"id": token_id},
        )
    ).first()
    if spent is None:
        raise AuthError(MessageCode.CAPABILITY_TOKEN_INVALID)


async def revoke(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, token_id: uuid.UUID
) -> bool:
    """Withdraw a capability before it expires. True if this call revoked
    it, False if it was already revoked, consumed or gone.

    Member-gated, like the mint: the floor to take a grant away is the
    floor to make one. RLS scopes the UPDATE to the caller's workspace,
    so a token id from another tenant simply matches no row and comes
    back False -- absent rather than forbidden, which is what a caller
    holding an id it should not know must be told.

    The revocation BITES because the SECURITY DEFINER authenticator reads
    ``revoked_at`` (migration 0015). A column the gate did not check
    would have been a revoke button that revokes nothing, which is worse
    than none: somebody would press it and stop worrying.
    """
    await require_role(session, org_id, actor_id, Role.member)
    result = await session.execute(
        text(
            "UPDATE capability_tokens SET revoked_at = now(), updated_at = now() "
            "WHERE id = :id AND revoked_at IS NULL AND consumed_at IS NULL"
        ),
        {"id": token_id},
    )
    return int(getattr(result, "rowcount", 0) or 0) == 1


__all__ = [
    "ACTION_ANNOTATION_BODY_PATCH",
    "ACTION_ANNOTATION_BODY_READ",
    "ACTION_ANNOTATION_BODY_WRITE",
    "ACTION_ATTACHMENT_READ",
    "ACTION_ATTACHMENT_WRITE",
    "ACTION_NOTE_PART_BODY_PATCH",
    "ACTION_NOTE_PART_BODY_READ",
    "ACTION_NOTE_PART_BODY_WRITE",
    "ACTION_TASK_DESCRIPTION_PATCH",
    "ACTION_TASK_DESCRIPTION_READ",
    "ACTION_TASK_DESCRIPTION_WRITE",
    "DEFAULT_TTL_SECONDS",
    "RAW_PREFIX",
    "RESOURCE_ANNOTATION",
    "RESOURCE_NOTE",
    "RESOURCE_NOTE_PART",
    "RESOURCE_TASK",
    "TEXT_BLOCK_KINDS",
    "TEXT_BLOCK_RESOURCE_KIND",
    "TEXT_BLOCK_VERBS",
    "AuthenticatedCapability",
    "MintResult",
    "authenticate",
    "is_capability_token",
    "mint",
    "revoke",
    "spend",
    "text_block_action",
    "text_block_resource_kind",
]
