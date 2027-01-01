"""Signup, login, org resolution, and auth hardening (W1b).

Pre-tenant (admin_session): ``users`` is not org-scoped and
org+membership creation goes through the SECURITY DEFINER function
``provision_organization`` (docs/adr/0015). Email verification,
password reset and JWT revocation are ported from bitvision_phoenix
(same stack) and adapted to Mycelium's DomainError + i18n pattern
(ADR-0024). One-shot tokens persist only a SHA-256 hash; the plaintext
leaves via the SystemMailer seam and is never stored.

Vocabulary: the core/domain term is ``org`` (RLS, ADR-0015,
unchanged). The user-facing rename to "workspace" lives in the
adapters.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import and_, exists, not_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import device_trust
from mycelium_core.attachment_store import get_attachment_store
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, as_tenant, tenant_session
from mycelium_core.errors import (
    AuthError,
    ConflictError,
    DomainError,
    ForbiddenError,
    NotFoundError,
)
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, render
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.auth_tokens import (
    EmailVerificationToken,
    PasswordResetToken,
    RefreshToken,
    RevokedToken,
)
from mycelium_core.models.user import User
from mycelium_core.security import create_access_token, hash_password, verify_password
from mycelium_core.services import actors as actors_svc
from mycelium_core.services import auth_throttle, methods
from mycelium_core.services.mailer import OutboundEmail, get_mailer
from mycelium_core.services.memberships import list_members

_log = logging.getLogger(__name__)

#: How a caller runs what must not delay its answer: a function and its
#: arguments, awaited once the answer has left (``BackgroundTasks.add_task``).
AfterAnswer = Callable[..., None]

# Cosmetic discriminator on the raw refresh token. Lookup is by SHA-256
# hash, so refresh tokens minted under the old "flow_rt_" brand keep
# validating after the rename; only newly minted tokens carry this prefix.
_REFRESH_PREFIX = "mycelium_rt_"


@dataclass(frozen=True, slots=True)
class TokenPair:
    """Access JWT + raw refresh token returned by login / refresh."""

    access_token: str
    refresh_token: str
    # When the session ends whatever is refreshed: a terminal's deadline
    # (docs/adr/0084). None for the web's sessions, which slide.
    ends_at: dt.datetime | None = None
    # The client's device token for this account (docs/adr/0128), set when a
    # session begins on a client that did not present one.
    device_token: str | None = None


@dataclass(frozen=True, slots=True)
class SignupResult:
    user_id: uuid.UUID
    org_id: uuid.UUID
    # None when email verification is required: the user has no usable
    # session until they verify (mirrors bitvision_phoenix).
    token: str | None
    refresh_token: str | None
    email_verification_required: bool
    device_token: str | None = None


@dataclass(frozen=True, slots=True)
class OrgMembership:
    id: uuid.UUID
    name: str
    role: str
    status: str
    # The owner's personal workspace (docs/adr/0101): the switcher marks it,
    # and an account-wide credential is not told it may act there.
    personal: bool = False


def _hash_token(raw: str) -> str:
    """SHA-256 hex of the token; only this is persisted."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _token_for(user: User, *, given_with: RefreshToken) -> str:
    """Access token carrying identity claims (email, is_admin) so the
    SPA can render the admin affordances without an extra round-trip;
    /auth/me remains the canonical, server-checked source.

    ``rid`` is the refresh token given with it. Closing a session revokes every
    one of its refresh tokens, spent ones too, so that row says whether the
    session is still open (:func:`require_open_session`)."""
    return create_access_token(
        user_id=str(user.id),
        extra={"email": user.email, "is_admin": user.is_admin, "rid": str(given_with.id)},
        not_after=given_with.family_expires_at,
    )


async def _mint_refresh_token(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    family_expires_at: dt.datetime | None = None,
) -> tuple[str, RefreshToken]:
    """Persist a fresh refresh row in ``family_id`` and return the
    plaintext (only the SHA-256 hash hits the DB) and the row. A family with
    a deadline hands it to every row, and no row lives past it."""
    raw = _REFRESH_PREFIX + secrets.token_urlsafe(32)
    expires = dt.datetime.now(dt.UTC) + dt.timedelta(
        seconds=get_settings().refresh_token_ttl_seconds
    )
    if family_expires_at is not None:
        expires = min(expires, family_expires_at)
    row = RefreshToken(
        family_id=family_id,
        user_id=user_id,
        token_hash=_hash_token(raw),
        expires_at=expires,
        family_expires_at=family_expires_at,
    )
    session.add(row)
    await session.flush()
    return raw, row


async def _issue_login_pair(
    session: AsyncSession, *, user: User, terminal: bool = False
) -> TokenPair:
    """Mint a fresh access JWT plus a brand-new refresh family. Used
    by login / login_mfa / verify_email — anywhere a brand-new session
    begins (NOT by /auth/refresh, which rotates inside an existing
    family).

    Every such session hands the client a device token, not the password
    login's alone: whoever signed up, or opened the link in the mail, is on a
    device that signed in, and their first password login must not wait behind
    an attacker's failures (docs/adr/0128).

    ``terminal``: the session a person unlocks a terminal with
    (docs/adr/0084). It ends ``terminal_session_max_seconds`` after now,
    however it is refreshed, instead of sliding like the web's."""
    deadline = (
        dt.datetime.now(dt.UTC) + dt.timedelta(seconds=get_settings().terminal_session_max_seconds)
        if terminal
        else None
    )
    refresh, row = await _mint_refresh_token(
        session, user_id=user.id, family_id=uuid.uuid4(), family_expires_at=deadline
    )
    return TokenPair(
        access_token=_token_for(user, given_with=row),
        refresh_token=refresh,
        ends_at=deadline,
        device_token=device_trust.mint(user.id),
    )


async def _provision_org(session: AsyncSession, *, name: str, user_id: uuid.UUID) -> uuid.UUID:
    result = await session.execute(
        text("SELECT provision_organization(:n, :u)"),
        {"n": name, "u": str(user_id)},
    )
    return uuid.UUID(str(result.scalar_one()))


def _page(page: str) -> str:
    return f"{get_settings().frontend_base_url.rstrip('/')}/{page}"


def _mailed_link(page: str, raw: str) -> str:
    """The page, with the token in the fragment. A browser keeps the fragment to
    itself, so the token is in no access log on the way; the page sends it in
    the body of its request."""
    return f"{get_settings().frontend_base_url.rstrip('/')}/{page}#token={raw}"


async def _mail(user: User, subject: MessageCode, body: MessageCode, **params: str | int) -> None:
    """One mail of this module, in the language the person reads Mycelium in."""
    lang = user.language or DEFAULT_LOCALE
    await get_mailer().send(
        OutboundEmail(
            to=user.email, subject=render(subject, lang), body=render(body, lang, **params)
        )
    )


async def _issue_verification(
    session: AsyncSession, *, user: User, body: MessageCode = MessageCode.AUTH_MAIL_VERIFY
) -> None:
    s = get_settings()
    raw = secrets.token_urlsafe(32)
    expires = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=s.email_verification_ttl_seconds)
    session.add(
        EmailVerificationToken(user_id=user.id, token_hash=_hash_token(raw), expires_at=expires)
    )
    await session.flush()
    await _mail(
        user,
        MessageCode.AUTH_MAIL_VERIFY_SUBJECT,
        body,
        url=_mailed_link("verify-email", raw),
        forgot=_page("forgot-password"),
    )


async def _after_the_answer(what: str, work: Callable[..., Awaitable[None]], *args: Any) -> None:
    """A failure once the caller has been answered has nobody to be told to but
    the log. No address in it: only the kind of the failure."""
    try:
        await work(*args)
    except Exception as exc:
        _log.error("%s failed after the answer (%s)", what, type(exc).__name__)


async def open_signup(
    *, email: str, password: str, org_name: str, after: AfterAnswer
) -> SignupResult | None:
    """:func:`signup` for a caller nobody vouches for.

    ``None`` where the address has to be confirmed first. The answer then says
    nothing of the address, neither in its words nor by the time it takes: what
    depends on it runs once the answer has left, through ``after``, and the mail
    tells whoever reads that mailbox. Where nothing is confirmed a signup opens a
    session, so the two cannot answer alike and a known address is refused.

    Opens its own sessions, one after the other: the mail is charged to its
    recipient first, and the charge must not wait for a connection while this
    request holds one."""
    if not get_settings().require_email_verification:
        async with admin_session() as session:
            return await signup(session, email=email, password=password, org_name=org_name)
    await auth_throttle.charge_recipient(email)
    after(_after_the_answer, "a signup", _signup_by_mail, email, password, org_name)
    return None


async def _signup_by_mail(email: str, password: str, org_name: str) -> None:
    """The account and its confirmation link, or, for an address that has one, a
    mail to its holder and nothing else: the password typed is not kept, or
    anyone could set it."""
    async with admin_session() as session:
        try:
            await signup(session, email=email, password=password, org_name=org_name)
            return
        except ConflictError as exc:
            if exc.code is not MessageCode.AUTH_ADDRESS_TAKEN:
                raise
        user = (await session.execute(select(User).where(User.email == email.lower()))).scalar_one()
        if user.email_verified_at is None:
            await _issue_verification(session, user=user, body=MessageCode.AUTH_MAIL_VERIFY_AGAIN)
            return
        await _mail(
            user,
            MessageCode.AUTH_MAIL_KNOWN_SUBJECT,
            MessageCode.AUTH_MAIL_KNOWN,
            login=_page("login"),
            forgot=_page("forgot-password"),
        )


async def _insert_user(session: AsyncSession, *, email: str, password_hash: str) -> User | None:
    """The new user, or None when the address has one. Of two signups at once
    the second waits here for the first to end, and then sees its user."""
    return (
        await session.execute(
            pg_insert(User)
            .values(email=email, password_hash=password_hash)
            .on_conflict_do_nothing(constraint="uq_users_email")
            .returning(User)
        )
    ).scalar_one_or_none()


async def signup(
    session: AsyncSession, *, email: str, password: str, org_name: str
) -> SignupResult:
    user = await _insert_user(session, email=email.lower(), password_hash=hash_password(password))
    if user is None:
        raise ConflictError(MessageCode.AUTH_ADDRESS_TAKEN)
    # Mint the actor handle BEFORE provisioning the org. provision_organization
    # inserts the membership, which fires trg_sync_identity_on_membership_insert
    # (migration 0085) — that trigger only creates the identity row when
    # users.handle is non-empty. Without this call the user would be visible
    # in the assignee picker (it sources users.handle) but unassignable
    # (lookup_by_handle queries the identities table) → DomainError on
    # self-assign.
    await actors_svc.mint_user_handle(session, user_id=user.id, seed=user.email)
    org_id = await _provision_org(session, name=org_name, user_id=user.id)
    require_verify = get_settings().require_email_verification
    token: str | None = None
    refresh_token: str | None = None
    device_token: str | None = None
    if require_verify:
        await _issue_verification(session, user=user)
    else:
        pair = await _issue_login_pair(session, user=user)
        token = pair.access_token
        refresh_token = pair.refresh_token
        device_token = pair.device_token
    return SignupResult(
        user_id=user.id,
        org_id=org_id,
        token=token,
        refresh_token=refresh_token,
        email_verification_required=require_verify,
        device_token=device_token,
    )


async def create_org_for_user(session: AsyncSession, *, user_id: uuid.UUID, name: str) -> uuid.UUID:
    """Create an additional org for an existing authenticated user (they
    become its owner). Powers in-app workspace creation, no re-auth."""
    # Defensive: pre-Stage-A users may still carry the empty-string
    # handle sentinel. Ensure it before the membership insert so the
    # identity-sync trigger has a real handle to copy.
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
    if not user.handle:
        await actors_svc.mint_user_handle(session, user_id=user_id, seed=user.email)
    return await _provision_org(session, name=name, user_id=user_id)


async def list_user_orgs(session: AsyncSession, *, user_id: uuid.UUID) -> list[OrgMembership]:
    """Orgs the user belongs to (pre-tenant; for the in-app switcher).
    Crosses the RLS boundary only via the SECURITY DEFINER
    ``list_user_organizations`` function (migration 0014)."""
    rows = await session.execute(
        text(
            "SELECT org_id, name, role, status, personal "
            "FROM list_user_organizations(:u) ORDER BY name"
        ),
        {"u": str(user_id)},
    )
    return [
        OrgMembership(
            id=uuid.UUID(str(r.org_id)),
            name=str(r.name),
            role=str(r.role),
            status=str(r.status),
            personal=bool(r.personal),
        )
        for r in rows
    ]


async def delete_org_for_user(
    session: AsyncSession, *, user_id: uuid.UUID, org_id: uuid.UUID
) -> None:
    """Hard-delete a workspace (owner only; refuses the user's sole
    workspace). The org-scoped data goes with it via ON DELETE CASCADE.
    Crosses the RLS boundary only through the SECURITY DEFINER
    ``delete_organization`` function (migration 0019), which re-checks
    both preconditions atomically (defense in depth).

    The SPA warns that deleting a workspace destroys ALL of its data, so
    the off-DB bytes have to go too: SQL cannot reach the object store,
    and the row CASCADE would silently orphan every S3 attachment. The
    blobs are purged FIRST, through a tenant session (``attachments`` is
    org-scoped and this one is a no-tenant admin session, which RLS
    fail-closes), exactly as ``trash.empty_trash`` and the project purge
    already do.
    """
    orgs = await list_user_orgs(session, user_id=user_id)
    target = next((o for o in orgs if o.id == org_id), None)
    if target is None:
        raise NotFoundError(MessageCode.ORG_NOT_FOUND)
    if target.role != "owner":
        raise ForbiddenError(MessageCode.WORKSPACE_NOT_OWNER)
    if len(orgs) <= 1:
        raise DomainError(MessageCode.WORKSPACE_SOLE)
    await _purge_org_attachment_blobs(org_id=org_id, user_id=user_id)
    await session.execute(
        text("SELECT delete_organization(:o, :u)"),
        {"o": str(org_id), "u": str(user_id)},
    )


async def _purge_org_attachment_blobs(*, org_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Delete every object-store blob owned by a workspace about to be
    hard-deleted. A no-op on the ``pg`` backend (the bytes are a column
    and die with the row); the S3 backend needs the explicit sweep.

    Failures are deliberately NOT swallowed: a half-purged bucket with
    the rows still present is recoverable (re-run the delete), whereas
    dropping the rows first and failing here loses the keys forever.
    """
    async with tenant_session(str(org_id), str(user_id)) as ts:
        rows = await ts.execute(
            select(Attachment.storage_key).where(Attachment.storage_key.is_not(None))
        )
        keys = [k for k in rows.scalars().all() if k]
    if not keys:
        return
    store = get_attachment_store(get_settings())
    for key in keys:
        await store.delete(key)


async def set_workspace_status(
    session: AsyncSession, *, user_id: uuid.UUID, org_id: uuid.UUID, status: str
) -> None:
    """Archive / unarchive a workspace (owner or admin). Archived
    workspaces are hidden from the switcher by default but stay usable.
    Routed through the SECURITY DEFINER ``set_organization_status``
    function (migration 0019)."""
    if status not in ("active", "archived"):
        raise DomainError(MessageCode.DOMAIN_ERROR)
    orgs = await list_user_orgs(session, user_id=user_id)
    target = next((o for o in orgs if o.id == org_id), None)
    if target is None:
        raise NotFoundError(MessageCode.ORG_NOT_FOUND)
    if target.role not in ("owner", "admin"):
        # WORKSPACE_NOT_OWNER, not RBAC_ROLE_INSUFFICIENT: the latter is a
        # TEMPLATE ("Role {current} is insufficient, requires >= {minimum}")
        # and this call site has no params to fill it, so ``render`` fell
        # back to the raw template and the user was shown literal braces.
        # It also matches what the SQL guard raises (set_organization_status
        # -> 'workspace.not_owner'), so both layers now speak with one voice.
        # ``admin`` is still accepted here for backward compatibility; the
        # product model has only member/owner, so every reachable failure
        # really is "you are not the owner".
        raise ForbiddenError(MessageCode.WORKSPACE_NOT_OWNER)
    await session.execute(
        text("SELECT set_organization_status(:o, :u, :s)"),
        {"o": str(org_id), "u": str(user_id), "s": status},
    )


async def set_workspace_personal(
    session: AsyncSession, *, user_id: uuid.UUID, org_id: uuid.UUID, personal: bool
) -> None:
    """Mark or unmark a workspace as its owner's personal one (docs/adr/0101).

    Pre-tenant like archiving: ``session`` is a no-tenant admin session and
    the write crosses the boundary through the SECURITY DEFINER
    ``set_organization_personal`` (migration 0059), whose triggers re-check
    both preconditions atomically.

    Owner only, and marking only while the owner is the sole member. Marking
    does not remove anyone: who loses access to a workspace is a decision
    the owner takes by removing them, knowingly, not a side effect of a
    flag. Unmarking needs only the owner; it lets account-wide credentials
    and new members in again, which is what the owner is asking for."""
    orgs = await list_user_orgs(session, user_id=user_id)
    target = next((o for o in orgs if o.id == org_id), None)
    if target is None:
        raise NotFoundError(MessageCode.ORG_NOT_FOUND)
    if target.role != "owner":
        raise ForbiddenError(MessageCode.WORKSPACE_NOT_OWNER)
    if personal:
        members = await list_members(session, org_id=org_id, actor_id=user_id)
        if any(m.user_id != user_id for m in members):
            raise DomainError(MessageCode.WORKSPACE_PERSONAL_NOT_SOLE)
        # The owner is the only member, so an active release here is theirs. The
        # database refuses it too (migration 0141); this says which one.
        async with as_tenant(session, org_id=org_id, user_id=user_id):
            active = await methods.active_release(session)
        if active is not None and active.org_id == org_id:
            raise DomainError(
                MessageCode.WORKSPACE_PERSONAL_METHODS_ACTIVE, version=active.declared_version
            )
    await session.execute(
        text("SELECT set_organization_personal(:o, :u, :p)"),
        {"o": str(org_id), "u": str(user_id), "p": personal},
    )


async def get_user(session: AsyncSession, *, user_id: uuid.UUID) -> User:
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise AuthError(MessageCode.AUTH_TOKEN_NO_SUB)
    return user


def _to_be_confirmed(user: User) -> bool:
    """Whether the account waits for its address to be confirmed, where that is
    asked: it opens no session until then."""
    return get_settings().require_email_verification and user.email_verified_at is None


@functools.cache
def _absent_account_hash() -> str:
    """Checked when the address has no account, so an unknown address costs
    the same hash comparison as a known one and the time to answer does not
    tell them apart. Made on first use: hashing at import would charge every
    process that imports this module, logins or not."""
    return hash_password(secrets.token_urlsafe(32))


@dataclass(frozen=True, slots=True)
class _Admission:
    """An attempt already charged: the buckets a session will clear, and
    whether the client presented a device token of the account."""

    buckets: tuple[str, ...]
    known_device: bool


async def _admit(*, email: str, device_token: str | None) -> _Admission:
    """Admit the attempt against the address's failure schedule (or the
    presented device's) and charge it, before the password is looked at. The
    lookup and the charge each end their session before the next one opens: a
    login that held one connection while its charge waited for a second
    would, with as many like it as the pool has connections, leave them all
    waiting."""
    async with admin_session() as session:
        row = (
            await session.execute(
                select(User.id, User.password_hash).where(User.email == email.lower())
            )
        ).one_or_none()
    buckets = auth_throttle.login_buckets(
        email=email,
        account=auth_throttle.LoginAccount(*row) if row else None,
        device=device_trust.read(device_token),
    )
    await auth_throttle.admit_login(*buckets)
    return _Admission(buckets=buckets, known_device=len(buckets) > 1)


async def _authenticate(session: AsyncSession, *, email: str, password: str) -> User:
    """Check the password of an admitted attempt. Only a session clears the
    charge (:func:`_issue_password_login`), so a right password that still
    needs its second factor clears nothing."""
    user = (
        await session.execute(select(User).where(User.email == email.lower()))
    ).scalar_one_or_none()
    if user is None:
        verify_password(password, _absent_account_hash())
        raise AuthError(MessageCode.AUTH_INVALID_CREDENTIALS)
    # The password first, whatever the account: a disabled one that answered
    # without it was told from the others by the time it took. An address still
    # to be confirmed is refused in the same words: its password is of whoever
    # signed up with it, so knowing it proves nothing. Answered apart (403, on
    # fceaa2c8), a signup and then a login with the same two values told anyone
    # whether an address had an account.
    if (
        not verify_password(password, user.password_hash)
        or not user.is_active
        or _to_be_confirmed(user)
    ):
        raise AuthError(MessageCode.AUTH_INVALID_CREDENTIALS)
    # The account is held until the session is written, and its password read
    # again: one reset since the check would leave a session opened with the old
    # one, which the reset did not see to close.
    held = select(User.password_hash).where(User.id == user.id).with_for_update(key_share=True)
    if await session.scalar(held) != user.password_hash:
        raise AuthError(MessageCode.AUTH_INVALID_CREDENTIALS)
    return user


async def _issue_password_login(
    session: AsyncSession, *, user: User, admission: _Admission, terminal: bool
) -> TokenPair:
    pair = await _issue_login_pair(session, user=user, terminal=terminal)
    await auth_throttle.clear_login(session, *admission.buckets)
    # A client that came in on its device token keeps it; any other gets one.
    return replace(pair, device_token=None) if admission.known_device else pair


async def login(
    *,
    email: str,
    password: str,
    terminal: bool = False,
    device_token: str | None = None,
) -> TokenPair:
    """Password login. Opens its own sessions, one after the other: see
    :func:`_admit`."""
    admission = await _admit(email=email, device_token=device_token)
    async with admin_session() as session:
        user = await _authenticate(session, email=email, password=password)
        if user.mfa_enabled_at is not None:
            # 401 mfa_required: the SPA pivots to /auth/login-mfa.
            raise AuthError(MessageCode.AUTH_MFA_REQUIRED)
        return await _issue_password_login(
            session, user=user, admission=admission, terminal=terminal
        )


async def login_mfa(
    *,
    email: str,
    password: str,
    totp_code: str,
    terminal: bool = False,
    device_token: str | None = None,
) -> TokenPair:
    """Combined password + TOTP/backup-code login (used once MFA is
    active). Consuming a backup code is persisted. Opens its own sessions,
    one after the other: see :func:`_admit`."""
    from mycelium_core.services.mfa import spend_code

    admission = await _admit(email=email, device_token=device_token)
    async with admin_session() as session:
        user = await _authenticate(session, email=email, password=password)
        if user.mfa_enabled_at is None:
            raise DomainError(MessageCode.AUTH_MFA_NOT_ENABLED)
        # A refusal is charged like a wrong password: the attempt was admitted
        # before the password check and nothing below clears it.
        await spend_code(session, user=user, code=totp_code)
        return await _issue_password_login(
            session, user=user, admission=admission, terminal=terminal
        )


# ---- email verification -------------------------------------------------


async def _owner_of_link(
    session: AsyncSession,
    link: type[EmailVerificationToken] | type[PasswordResetToken],
    raw_token: str,
) -> User | None:
    """The account a mailed link is for, held until the transaction ends. The
    link's row is read after it: two requests at once with one link both found
    it unused (measured on 9d0e5dbe), and two links of one reset each other's
    password. The account and not the link, because a reset spends the others
    of the account too."""
    owner = select(link.user_id).where(link.token_hash == _hash_token(raw_token))
    found = await session.execute(
        select(User).where(User.id == owner.scalar_subquery()).with_for_update(key_share=True)
    )
    return found.scalar_one_or_none()


async def verify_email(session: AsyncSession, *, raw_token: str) -> TokenPair:
    """Consume a verification token, mark the email verified, return a
    fresh token pair. Invalid/expired/used all collapse to one error
    (no oracle on token existence)."""
    user = await _owner_of_link(session, EmailVerificationToken, raw_token)
    if user is None:
        raise AuthError(MessageCode.AUTH_VERIFICATION_TOKEN_INVALID)
    now = dt.datetime.now(dt.UTC)
    row = (
        await session.execute(
            select(EmailVerificationToken).where(
                EmailVerificationToken.token_hash == _hash_token(raw_token)
            )
        )
    ).scalar_one()
    if row.used_at is not None or row.expires_at < now:
        raise AuthError(MessageCode.AUTH_VERIFICATION_TOKEN_INVALID)
    row.used_at = now
    if user.email_verified_at is None:
        user.email_verified_at = now
    await session.flush()
    return await _issue_login_pair(session, user=user)


async def resend_verification(*, email: str, after: AfterAnswer) -> None:
    """Mint a fresh verification token. Answers the same whether or not a
    mail leaves (account-enumeration avoidance), and in the same time: what
    depends on the address runs once the answer has left, through ``after``,
    so the outcome is visible only via the mailbox. The address is charged
    first, in a session of its own, and a refusal of that is told."""
    await auth_throttle.charge_recipient(email)
    after(_after_the_answer, "a verification mail", _resend_verification, email)


async def _resend_verification(email: str) -> None:
    async with admin_session() as session:
        user = (
            await session.execute(
                select(User).where(User.email == email.lower(), User.email_verified_at.is_(None))
            )
        ).scalar_one_or_none()
        if user is not None:
            await _issue_verification(session, user=user)


# ---- password reset -----------------------------------------------------


async def request_password_reset(*, email: str, ip: str | None = None, after: AfterAnswer) -> None:
    """Issue a reset token and email it. Answers the same whether or not
    the address exists, and in the same time: see :func:`resend_verification`."""
    await auth_throttle.charge_recipient(email)
    after(_after_the_answer, "a password reset mail", _send_password_reset, email, ip)


async def _send_password_reset(email: str, ip: str | None) -> None:
    async with admin_session() as session:
        user = (
            await session.execute(select(User).where(User.email == email.lower()))
        ).scalar_one_or_none()
        if user is not None:
            await _issue_password_reset(session, user=user, ip=ip)


async def _issue_password_reset(session: AsyncSession, *, user: User, ip: str | None) -> None:
    s = get_settings()
    raw = secrets.token_urlsafe(32)
    expires = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=s.password_reset_ttl_minutes)
    session.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=_hash_token(raw),
            expires_at=expires,
            requested_ip=ip,
        )
    )
    await session.flush()
    await _mail(
        user,
        MessageCode.AUTH_MAIL_RESET_SUBJECT,
        MessageCode.AUTH_MAIL_RESET,
        url=_mailed_link("reset-password", raw),
        minutes=s.password_reset_ttl_minutes,
    )


async def reset_password(
    session: AsyncSession, *, raw_token: str, new_password: str, after: AfterAnswer
) -> None:
    """Consume a reset token, set the new password, invalidate every other
    outstanding reset token for that user (defence in depth), and close every
    session of the account: whoever resets a password may be putting somebody
    out. The credentials of agents and the connected apps stay, and the mail
    that confirms the change, sent through ``after``, says so
    (docs/adr/0137)."""
    user = await _owner_of_link(session, PasswordResetToken, raw_token)
    if user is None:
        raise AuthError(MessageCode.AUTH_RESET_TOKEN_INVALID)
    now = dt.datetime.now(dt.UTC)
    row = (
        await session.execute(
            select(PasswordResetToken).where(
                PasswordResetToken.token_hash == _hash_token(raw_token)
            )
        )
    ).scalar_one()
    if row.used_at is not None or row.expires_at <= now:
        raise AuthError(MessageCode.AUTH_RESET_TOKEN_INVALID)
    user.password_hash = hash_password(new_password)
    row.used_at = now
    siblings = (
        (
            await session.execute(
                select(PasswordResetToken).where(
                    PasswordResetToken.user_id == user.id,
                    PasswordResetToken.used_at.is_(None),
                    PasswordResetToken.id != row.id,
                )
            )
        )
        .scalars()
        .all()
    )
    for sib in siblings:
        sib.used_at = now
    await session.flush()
    # After the account is held: a login writes its session holding it too, so
    # what is open is all here.
    open_families = select(RefreshToken.family_id).where(
        RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)
    )
    await _revoke_families(session, (await session.scalars(open_families.distinct())).all())
    # The owner proved the mailbox: the address's failures are forgotten, so a
    # person past the limit gets back in from any device. Their known devices
    # start afresh with the new password (``auth_throttle.login_buckets``).
    await auth_throttle.clear_login(session, auth_throttle.identity_bucket(user.email))
    after(_after_the_answer, "a changed password mail", _send_password_changed, user.id)


async def _send_password_changed(user_id: uuid.UUID) -> None:
    async with admin_session() as session:
        user = await session.get_one(User, user_id)
        await _mail(
            user,
            MessageCode.AUTH_MAIL_CHANGED_SUBJECT,
            MessageCode.AUTH_MAIL_CHANGED,
            connections=_page("settings/connections"),
            forgot=_page("forgot-password"),
        )


# ---- JWT revocation -----------------------------------------------------


async def revoke_token(
    session: AsyncSession,
    *,
    jti: uuid.UUID,
    expires_at: dt.datetime,
    subject_id: uuid.UUID | None,
    revoked_by: uuid.UUID | None,
    reason: str | None = None,
) -> None:
    """Revoke a JWT by its ``jti``. Idempotent (ON CONFLICT DO
    NOTHING): re-revoking the same token is a no-op."""
    stmt = (
        pg_insert(RevokedToken)
        .values(
            jti=jti,
            revoked_at=dt.datetime.now(dt.UTC),
            expires_at=expires_at,
            revoked_by=revoked_by,
            subject_id=subject_id,
            reason=reason,
        )
        .on_conflict_do_nothing(index_elements=[RevokedToken.jti])
    )
    await session.execute(stmt)
    await session.flush()


async def require_open_session(session: AsyncSession, *, claims: Mapping[str, Any]) -> None:
    """Refuse the access token of a session that has ended, or one revoked by
    itself. The one place where this is decided (docs/adr/0137).

    A token that names no refresh token is refused too: it is one from before
    they did, at most an hour old, and the client renews it like an expired
    one.

    By the row and not by the family: PostgreSQL read the whole table to say
    that a family of 2,000 rotations was closed (22 ms among 100,000 rows)."""
    try:
        given_with, jti = uuid.UUID(claims["rid"]), uuid.UUID(claims["jti"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise AuthError(MessageCode.AUTH_TOKEN_INVALID) from exc
    is_open = exists().where(RefreshToken.id == given_with, RefreshToken.revoked_at.is_(None))
    revoked = exists().where(RevokedToken.jti == jti)
    if not await session.scalar(select(and_(is_open, not_(revoked)))):
        raise AuthError(MessageCode.AUTH_TOKEN_REVOKED)


# ---- Refresh-token rotation ---------------------------------------------


async def _hold_family(session: AsyncSession, family_id: uuid.UUID) -> None:
    """One request at a time reads and writes a family, until its transaction
    ends. The family and not the row of the token: a rotation adds a row that
    a revocation running beside it does not see, and that session outlived the
    family; two reuses of different tokens would each wait for the other's row."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"refresh_family:{family_id}"},
    )


async def _revoke_families(session: AsyncSession, family_ids: Iterable[uuid.UUID]) -> None:
    """End these sessions: no token of theirs, refresh or access, is good
    again. Used on logout, on reuse detection (token-theft signal) and by a
    password reset."""
    # Always in one order, so that two resets do not wait for each other.
    held = sorted(family_ids)
    for family_id in held:
        await _hold_family(session, family_id)
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id.in_(held), RefreshToken.revoked_at.is_(None))
        .values(revoked_at=dt.datetime.now(dt.UTC))
    )


async def refresh_session(*, raw_refresh: str) -> TokenPair:
    """Rotate a refresh token: validate, mark the presented row used,
    mint a successor inside the same family, return the new pair.

    Failure modes (all collapse to ``AUTH_TOKEN_INVALID`` so the SPA
    pivots to /login uniformly):

    - unknown / malformed token
    - expired
    - the account is disabled
    - revoked (family was revoked by logout or by an earlier reuse)
    - **reuse**: the row already has ``used_at`` set. This is the
      theft signal: revoke every active sibling in the family so the
      attacker's stolen branch loses access alongside the legitimate
      one.

    Opens its own session, so that the revocation is committed before the
    refusal is raised. It used to be written by a second session inside the
    first: a request held two connections, and 45 of them at once left the pool
    empty and most of them with a 500 (38, measured on 8fa24afb).
    """
    async with admin_session() as session:
        pair = await _rotate(session, raw_refresh=raw_refresh)
    if pair is None:
        raise AuthError(MessageCode.AUTH_TOKEN_INVALID)
    return pair


async def _rotate(session: AsyncSession, *, raw_refresh: str) -> TokenPair | None:
    """The new pair, or None for a token already used, once its family is
    revoked: the caller commits that before it refuses."""
    presented = RefreshToken.token_hash == _hash_token(raw_refresh)
    family_id = await session.scalar(select(RefreshToken.family_id).where(presented))
    if family_id is None:
        raise AuthError(MessageCode.AUTH_TOKEN_INVALID)
    # Before the row is read: of five requests at once with one token, all five
    # read it unused and got a pair each (measured on fceaa2c8), and nobody was
    # told that the token had been copied.
    await _hold_family(session, family_id)
    now = dt.datetime.now(dt.UTC)
    row = (await session.execute(select(RefreshToken).where(presented))).scalar_one_or_none()
    if row is None or row.revoked_at is not None or row.expires_at <= now:
        raise AuthError(MessageCode.AUTH_TOKEN_INVALID)
    if row.used_at is not None:
        # Theft signal: the rotation already happened, yet this row
        # is being presented again.
        await _revoke_families(session, [row.family_id])
        return None
    user = (await session.execute(select(User).where(User.id == row.user_id))).scalar_one_or_none()
    # A disabled account was given a pair that every route then refused. The
    # token is neither spent nor revoked: disabling is reversible, and what it
    # leaves open must not depend on whether a page tried to renew meanwhile.
    if user is None or not user.is_active:
        raise AuthError(MessageCode.AUTH_TOKEN_INVALID)
    # Refuse to keep a session alive for an unverified account (mirrors the
    # login path's precondition). Failed logins on the address do not touch a
    # session already open: they are somebody else's attempts.
    if _to_be_confirmed(user):
        raise ForbiddenError(MessageCode.AUTH_EMAIL_NOT_VERIFIED)

    row.used_at = now
    new_raw, successor = await _mint_refresh_token(
        session,
        user_id=user.id,
        family_id=row.family_id,
        family_expires_at=row.family_expires_at,
    )
    row.replaced_by_id = successor.id
    await session.flush()
    return TokenPair(
        access_token=_token_for(user, given_with=successor),
        refresh_token=new_raw,
        ends_at=row.family_expires_at,
    )


async def revoke_refresh_family(session: AsyncSession, *, raw_refresh: str) -> None:
    """Revoke the whole family that owns ``raw_refresh`` (logout).
    Silent on unknown tokens — a logout request should never leak
    whether a credential was valid."""
    row = (
        await session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == _hash_token(raw_refresh))
        )
    ).scalar_one_or_none()
    if row is None:
        return
    await _revoke_families(session, [row.family_id])
