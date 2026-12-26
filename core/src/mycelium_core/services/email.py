"""Email service (docs/adr/0023, FR-7).

Account CRUD with the secret stored as a Fernet envelope (never
echoed), idempotent per-account sync (skip known
provider_message_id), per-account fault isolation, email-to-task with
a source link, and reply-in-thread. The connector is injected so the
external IMAP/SMTP boundary is a seam (tests pass a fake).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import String, cast, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.concurrency import optimistic_update
from mycelium_core.config import get_settings
from mycelium_core.crypto import decrypt_secret, encrypt_secret
from mycelium_core.email_connector import (
    EmailConnector,
    OutgoingMessage,
    connector_for,
)
from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.google_api import GoogleApiClient, google_api_client
from mycelium_core.i18n import MessageCode
from mycelium_core.mail_transport import certificates_only
from mycelium_core.models.email import (
    EmailAccount,
    EmailAccountDefaultTag,
    EmailAccountStatus,
    EmailMessage,
    EmailProvider,
    EmailResponderJob,
)
from mycelium_core.models.membership import Role
from mycelium_core.models.memory_blob import BlobSource
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.services import audit, tag_assignment
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.rbac import require_role

_log = logging.getLogger("mycelium.email")

_ACCOUNT_UPDATABLE = frozenset(
    {
        "display_name",
        "imap_host",
        "imap_port",
        "smtp_host",
        "smtp_port",
        "server_certificate",
        "status",
        "ingest_to_memory",
        "auto_draft_replies",
    }
)

#: Where the secret of an account is sent, and what says it got there.
_SERVER_FIELDS = ("imap_host", "imap_port", "smtp_host", "smtp_port", "server_certificate")

#: The servers a Google token is for.
_GOOGLE_SERVER: dict[str, Any] = {
    "imap_host": "imap.gmail.com",
    "imap_port": 993,
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "server_certificate": None,
}

# Memory-ingest constants (task 2a901dee, ADR-0023 + memory channel).
# The BlobSource (source_kind, source_id) IS the idempotency map
# email_message -> blob, so no separate mapping table is needed.
_INGEST_SOURCE_KIND = "email_message"
# Per-sync ingest cap = natural backpressure: a first opt-in with a large
# backlog drains over several sweeps instead of one burst (the steer is
# "process everything without ever clogging"). New mail is newest-first so
# it is never starved by the backlog.
_INGEST_BATCH_CAP = 50
# Bound the embedded text per message (cost + the embedder's window).
_INGEST_BODY_MAX = 8000


@dataclass(frozen=True)
class SyncResult:
    account_id: uuid.UUID
    fetched: int
    created: int
    ok: bool
    error: str | None = None
    ingested: int = 0


async def get_account(
    session: AsyncSession, *, org_id: uuid.UUID, account_id: uuid.UUID
) -> EmailAccount:
    a = (
        await session.execute(select(EmailAccount).where(EmailAccount.id == account_id))
    ).scalar_one_or_none()
    if a is None:
        raise NotFoundError(MessageCode.EMAIL_ACCOUNT_NOT_FOUND)
    return a


async def list_accounts(session: AsyncSession, *, org_id: uuid.UUID) -> list[EmailAccount]:
    return list(
        (await session.execute(select(EmailAccount).order_by(EmailAccount.email_address)))
        .scalars()
        .all()
    )


def _checked_certificate(pem: str | None) -> str | None:
    """What is stored of a certificate a person supplies: the certificates in
    it and nothing else, or a refusal now rather than at the next sync. Blank
    is none, which goes back to the system's authorities."""
    if pem is None or not pem.strip():
        return None
    try:
        return certificates_only(pem)
    except ValueError as exc:
        raise DomainError(MessageCode.EMAIL_CERTIFICATE_INVALID) from exc


async def create_account(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    provider: EmailProvider,
    email_address: str,
    secret: str,
    display_name: str | None = None,
    imap_host: str | None = None,
    imap_port: int | None = None,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    server_certificate: str | None = None,
) -> EmailAccount:
    await require_role(session, org_id, actor_id, Role.member)
    account = EmailAccount(
        org_id=org_id,
        provider=provider,
        email_address=email_address,
        display_name=display_name,
        imap_host=imap_host,
        imap_port=imap_port,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        server_certificate=_checked_certificate(server_certificate),
        secret_encrypted=encrypt_secret(secret),
        status=EmailAccountStatus.active,
    )
    try:
        async with session.begin_nested():
            session.add(account)
            await session.flush()
    except IntegrityError as exc:
        raise DomainError(MessageCode.EMAIL_ACCOUNT_DUPLICATE) from exc
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_account",
        entity_id=account.id,
        action="create",
    )
    return account


async def connect_google(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    email_address: str,
    refresh_token: str,
) -> None:
    """Store the token Google gave for an address, on the account the workspace
    has for it or on a new one. Google's servers are written with it: any member
    may have made that account, with a server of their own, and the token of the
    address's owner was sent there (measured on 9d0e5dbe)."""
    await require_role(session, org_id, actor_id, Role.member)
    account = (
        await session.execute(
            select(EmailAccount)
            .where(EmailAccount.email_address == email_address)
            .with_for_update(key_share=True)
        )
    ).scalar_one_or_none()
    action = "create" if account is None else "set_secret"
    if account is None:
        account = EmailAccount(org_id=org_id, email_address=email_address)
        session.add(account)
    else:
        account.version += 1
    account.provider = EmailProvider.gmail
    account.secret_encrypted = encrypt_secret(refresh_token)
    account.status = EmailAccountStatus.active
    account.last_error = None
    for field, value in _GOOGLE_SERVER.items():
        setattr(account, field, value)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_account",
        entity_id=account.id,
        action=action,
    )


def _require_secret_with_server(
    account: EmailAccount, values: dict[str, Any], secret: str | None
) -> None:
    """Refuse another server, port or certificate that does not come with the
    account's password: the stored one, which nobody can read back, would be
    sent where whoever changes the account likes, and any member may (measured
    on d9adc1ee). A field sent with the value it has changes nothing. The token
    of a Google account is good for Google alone, so no server but Google's is
    taken for it, with or without a secret.

    Not ``provider_endpoint.require_key_with_address``: there an address left
    out means the platform's, which needs no key, while here a field cleared is
    another server too, the port's default or none."""
    moved = any(f in values and values[f] != getattr(account, f) for f in _SERVER_FIELDS)
    if moved and account.provider is EmailProvider.gmail:
        raise DomainError(MessageCode.EMAIL_SERVER_IS_GOOGLE)
    if (moved or secret is not None) and not secret:
        raise DomainError(MessageCode.EMAIL_SERVER_NEEDS_PASSWORD)


async def update_account(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    account_id: uuid.UUID,
    expected_version: int,
    values: dict[str, Any],
    secret: str | None = None,
) -> int:
    """Change an account, and its ``secret`` in the same write when given,
    which a change of its server needs (:func:`_require_secret_with_server`)."""
    if not (values or secret) or set(values) - _ACCOUNT_UPDATABLE:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    await require_role(session, org_id, actor_id, Role.member)
    account = await get_account(session, org_id=org_id, account_id=account_id)
    if "server_certificate" in values:
        values = {
            **values,
            "server_certificate": _checked_certificate(values["server_certificate"]),
        }
    # Held until the write, so that the server compared is the one replaced:
    # another member's change could land in between, and the one it overwrote
    # come back as unchanged, with the password given for the new one.
    await session.refresh(account, with_for_update={"key_share": True})
    if account.version == expected_version:  # else the write below says it is stale
        _require_secret_with_server(account, values, secret)
    new_version = await optimistic_update(
        session,
        EmailAccount,
        pk=account_id,
        expected_version=expected_version,
        values=values | ({"secret_encrypted": encrypt_secret(secret)} if secret else {}),
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_account",
        entity_id=account_id,
        action="update",
        diff={k: str(v) for k, v in values.items()} | ({"secret": "changed"} if secret else {}),
    )
    return new_version


async def set_secret(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    account_id: uuid.UUID,
    expected_version: int,
    secret: str,
) -> int:
    """Rotate the opaque secret. Stored encrypted; never logged."""
    await require_role(session, org_id, actor_id, Role.member)
    await get_account(session, org_id=org_id, account_id=account_id)
    new_version = await optimistic_update(
        session,
        EmailAccount,
        pk=account_id,
        expected_version=expected_version,
        values={"secret_encrypted": encrypt_secret(secret)},
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_account",
        entity_id=account_id,
        action="set_secret",
    )
    return new_version


async def _tag_kinds(session: AsyncSession, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, TagKind]:
    """``id -> kind`` for every requested tag, in one query. RLS scopes
    ``tags`` to the org, so another workspace's tag simply does not come
    back and the whole set is refused with TAG_NOT_FOUND -- a caller
    cannot bind an account to a tag it cannot see."""
    if not ids:
        return {}
    rows = (await session.execute(select(Tag.id, Tag.kind).where(Tag.id.in_(list(ids))))).all()
    kinds: dict[uuid.UUID, TagKind] = {tag_id: kind for tag_id, kind in rows}
    if any(tag_id not in kinds for tag_id in ids):
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    return kinds


async def default_tag_ids(session: AsyncSession, account_id: uuid.UUID) -> set[uuid.UUID]:
    """The tag ids auto-applied to everything ingested from this account."""
    rows = await session.execute(
        select(EmailAccountDefaultTag.tag_id).where(EmailAccountDefaultTag.account_id == account_id)
    )
    return set(rows.scalars().all())


async def default_tags_by_account(
    session: AsyncSession, *, account_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[Tag]]:
    """Default ``Tag`` rows per account (single query, ordered by
    kind/name), for serialisation on ``EmailAccountOut``."""
    if not account_ids:
        return {}
    rows = await session.execute(
        select(EmailAccountDefaultTag.account_id, Tag)
        .join(Tag, Tag.id == EmailAccountDefaultTag.tag_id)
        .where(EmailAccountDefaultTag.account_id.in_(list(account_ids)))
        .order_by(Tag.kind, Tag.name)
    )
    out: dict[uuid.UUID, list[Tag]] = {}
    for account_id, tag in rows.all():
        out.setdefault(account_id, []).append(tag)
    return out


async def set_default_tags(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    account_id: uuid.UUID,
    expected_version: int,
    tag_ids: Sequence[uuid.UUID],
) -> int:
    """Replace the account's default-tag set (typ. client + project).
    Validates every tag is visible in the tenant (404 otherwise — an
    explicit set, unlike the silent drop on the ingest path) and that
    the set is a legal structural configuration, then bumps the account
    version (optimistic-lock guard for the SPA)."""
    await require_role(session, org_id, actor_id, Role.member)
    await get_account(session, org_id=org_id, account_id=account_id)
    wanted = list(dict.fromkeys(tag_ids))  # dedupe, preserve order
    kinds = await _tag_kinds(session, wanted)
    if any(kind in (TagKind.client, TagKind.project) for kind in kinds.values()):
        # The structural rule (at most one client, at most one project,
        # and the project's client wins) is checked HERE, at
        # CONFIGURATION time, by the same resolver the ingest paths use.
        # ``email_to_task`` / ``email_to_note`` union this set into
        # ``resolve_structural``, so a mailbox bound to two clients would
        # otherwise only blow up during a later sync, on a message the
        # user cannot connect back to the setting they changed.
        # entity="note" is the permissive shape (project optional): a
        # mailbox bound to a client alone is a legitimate configuration.
        # Guarded by the ``any`` above so a purely free-form default set
        # does not materialise the default client as a side effect.
        await tag_assignment.resolve_structural(
            session, org_id=org_id, actor_id=actor_id, entity="note", requested=wanted
        )
    await session.execute(
        delete(EmailAccountDefaultTag).where(EmailAccountDefaultTag.account_id == account_id)
    )
    for tid in wanted:
        session.add(EmailAccountDefaultTag(account_id=account_id, org_id=org_id, tag_id=tid))
    await session.flush()
    new_version = await optimistic_update(
        session,
        EmailAccount,
        pk=account_id,
        expected_version=expected_version,
        values={},
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_account",
        entity_id=account_id,
        action="set_default_tags",
        diff={"tag_ids": ",".join(str(t) for t in wanted)},
    )
    return new_version


async def delete_account(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    account_id: uuid.UUID,
) -> None:
    await require_role(session, org_id, actor_id, Role.member)
    a = await get_account(session, org_id=org_id, account_id=account_id)
    await session.delete(a)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_account",
        entity_id=account_id,
        action="delete",
    )


async def access_token_for(
    account: EmailAccount,
    *,
    google_api: GoogleApiClient | None = None,
) -> str:
    """Return a usable secret for the connector. For provider=gmail the
    stored ``secret_encrypted`` is a refresh token: exchange it at
    Google's token endpoint for a short-lived access token (XOAUTH2 uses
    the access token, not the refresh token). For non-gmail providers it
    is the IMAP password (or app password) and is returned as-is.

    The Google HTTP boundary is a Protocol seam (``GoogleApiClient``) so
    tests inject a fake; prod uses the real REST client."""
    plaintext = decrypt_secret(account.secret_encrypted)
    if account.provider is not EmailProvider.gmail:
        return plaintext
    s = get_settings()
    if not s.google_configured:
        raise DomainError(MessageCode.OAUTH_NOT_CONFIGURED)
    api = google_api or google_api_client()
    try:
        token = await api.refresh_access_token(
            refresh_token=plaintext,
            client_id=s.google_client_id,
            client_secret=s.google_client_secret,
        )
    except Exception as exc:
        raise DomainError(MessageCode.OAUTH_REFRESH_FAILED, detail=str(exc)) from exc
    return token.access_token


async def _resolve_connector(
    account: EmailAccount,
    connector: EmailConnector | None,
    *,
    google_api: GoogleApiClient | None = None,
) -> EmailConnector:
    if connector is not None:
        return connector
    secret = await access_token_for(account, google_api=google_api)
    return connector_for(account, secret)


def _message_id_sha256(message_id: str) -> bytes:
    """What a tombstone keeps of a ``Message-ID``: the digest the erasure
    computes in SQL, ``sha256(convert_to(btrim(message_id), 'UTF8'))``
    (``services.note_erasure``). ``btrim`` with no argument strips spaces
    only, so this does too."""
    return hashlib.sha256(message_id.strip(" ").encode("utf-8")).digest()


async def sync_account(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    account_id: uuid.UUID,
    connector: EmailConnector | None = None,
    limit: int = 50,
) -> SyncResult:
    """Idempotent: known provider_message_id is skipped. Connector
    failure records status/last_error and raises (the caller asked for
    this one account); use :func:`sync_all_accounts` for fault-isolated
    multi-account sync."""
    await require_role(session, org_id, actor_id, Role.member)
    account = await get_account(session, org_id=org_id, account_id=account_id)
    conn = await _resolve_connector(account, connector)
    try:
        fetched = await conn.fetch(limit=limit)
    except Exception as exc:
        await session.execute(
            update(EmailAccount)
            .where(EmailAccount.id == account_id)
            .values(status=EmailAccountStatus.error, last_error=str(exc))
        )
        if isinstance(exc, DomainError):
            # The connector already said what is wrong (an address refused, a
            # certificate that does not verify): its code is the answer.
            raise
        raise DomainError(MessageCode.EMAIL_SYNC_FAILED, detail=str(exc)) from exc

    known = set(
        (
            await session.execute(
                select(EmailMessage.provider_message_id).where(
                    EmailMessage.account_id == account_id
                )
            )
        )
        .scalars()
        .all()
    )
    # A message whose note was erased is a tombstone that kept only the
    # SHA-256 of its Message-ID (docs/adr/0106): listed again under another
    # provider id (a reset UIDVALIDITY), it is recognised by that and stays
    # out.
    erased = set(
        (
            await session.execute(
                select(EmailMessage.erased_message_id_sha256).where(
                    EmailMessage.account_id == account_id,
                    EmailMessage.erased_message_id_sha256.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    created = 0
    for m in fetched:
        if m.provider_message_id in known:
            continue
        if m.message_id and _message_id_sha256(m.message_id) in erased:
            known.add(m.provider_message_id)
            continue
        session.add(
            EmailMessage(
                org_id=org_id,
                account_id=account_id,
                provider_message_id=m.provider_message_id,
                thread_id=m.thread_id,
                message_id=m.message_id,
                in_reply_to=m.in_reply_to,
                from_addr=m.from_addr,
                to_addrs=", ".join(m.to_addrs),
                subject=m.subject,
                body_text=m.body_text,
                snippet=(m.body_text or "")[:500] or None,
                received_at=m.received_at,
                is_bulk=m.is_bulk,
                raw_size=m.raw_size,
            )
        )
        known.add(m.provider_message_id)
        created += 1
    # Persist the new messages before ingest queries them.
    await session.flush()
    # Memory ingest (task 2a901dee): per-account opt-in, after the messages
    # are persisted. Wrapped in a SAVEPOINT + broad catch so an ingest
    # failure (a transient DB error, an INSUFFICIENT_CREDITS / RateCard /
    # dim-mismatch DomainError from write_blob's billing/embed path, ...)
    # rolls back ONLY the ingest's own writes and never the synced messages
    # -- neither this account's nor, under the worker's one-session sweep,
    # the other accounts' already-flushed rows (FR-7 per-account isolation).
    # The failure is surfaced on the account (last_error), never masked as a
    # clean sync.
    ingested = 0
    ingest_error: str | None = None
    if account.ingest_to_memory:
        try:
            async with session.begin_nested():
                ingested = await ingest_account_to_memory(
                    session, org_id=org_id, actor_id=actor_id, account_id=account_id
                )
        except Exception as exc:  # savepoint rolled back; isolate from the sync
            ingest_error = str(exc)
            _log.warning("email ingest failed for account=%s: %s", account_id, exc)
    # Autonomous responder (WS-4): enqueue a draft-reply job per new non-bulk
    # message when the account opted in AND the responder is enabled. The
    # worker drafts later; nothing is ever sent without human approval.
    # Best-effort + savepoint-isolated, like the ingest block above.
    if account.auto_draft_replies and get_settings().email_responder_enabled:
        try:
            async with session.begin_nested():
                await enqueue_pending_drafts(
                    session, org_id=org_id, user_id=actor_id, account_id=account_id
                )
        except Exception as exc:  # savepoint rolled back; never blocks the sync
            _log.warning("email draft enqueue failed for account=%s: %s", account_id, exc)
    # Status reflects the OUTCOME: the fetch+persist succeeded (active), and
    # an ingest failure (if any) is recorded in last_error rather than
    # committing a green "no error" row over a silently failed ingest.
    await session.execute(
        update(EmailAccount)
        .where(EmailAccount.id == account_id)
        .values(
            status=EmailAccountStatus.active,
            last_error=ingest_error,
            last_sync_at=dt.datetime.now(tz=dt.UTC),
        )
    )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_account",
        entity_id=account_id,
        action="sync",
        diff={"fetched": str(len(fetched)), "created": str(created), "ingested": str(ingested)},
    )
    return SyncResult(
        account_id=account_id,
        fetched=len(fetched),
        created=created,
        ok=True,
        ingested=ingested,
    )


def _ingest_body(m: EmailMessage) -> str:
    """The text materialised into the memory blob: a normalised header
    preamble (searchable) + the body, truncated. ``from_addr`` is NOT NULL
    so this is never empty even for a bodyless message."""
    lines = [
        f"Subject: {m.subject}" if m.subject else "Subject: (no subject)",
        f"From: {m.from_addr}",
    ]
    if m.to_addrs:
        lines.append(f"To: {m.to_addrs}")
    lines.append("")
    lines.append((m.body_text or "").strip())
    return "\n".join(lines).strip()[:_INGEST_BODY_MAX]


async def ingest_account_to_memory(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    account_id: uuid.UUID,
    cap: int = _INGEST_BATCH_CAP,
) -> int:
    """Materialise the account's non-bulk, not-yet-ingested messages as
    memory blobs on the 'email' channel (newest first, capped). Idempotent
    via the BlobSource natural key, so a re-sync never duplicates a blob
    and a first opt-in backfills the history a batch per sweep. Returns the
    number of messages ingested this call."""
    not_ingested = ~(
        select(BlobSource.blob_id)
        .where(
            BlobSource.org_id == org_id,
            BlobSource.source_kind == _INGEST_SOURCE_KIND,
            BlobSource.source_id == cast(EmailMessage.id, String),
        )
        .exists()
    )
    rows = (
        (
            await session.execute(
                select(EmailMessage)
                .where(
                    EmailMessage.account_id == account_id,
                    EmailMessage.is_bulk.is_(False),
                    EmailMessage.erased_at.is_(None),
                    not_ingested,
                )
                .order_by(EmailMessage.received_at.desc())
                .limit(cap)
                # Held until the blobs are written: an erasure of a note made
                # from one of these messages turns it into a tombstone with an
                # UPDATE, which waits for this, and then deletes the blob
                # written here (services.note_erasure). An erasure that holds
                # the row first leaves it out of this list once it commits.
                .with_for_update(read=True)
            )
        )
        .scalars()
        .all()
    )
    # Per-account default tags (WS-1): every ingested blob is born tagged
    # (typ. client + project), so email memory is filterable by client /
    # project. write_blob merges these with the 'email' channel tag.
    tag_ids = list(await default_tag_ids(session, account_id))
    for m in rows:
        await memory_svc.write_blob(
            session,
            org_id=org_id,
            actor_id=actor_id,
            project_id=None,
            text_body=_ingest_body(m),
            operation_id=f"email-ingest:{m.id}",
            namespace="email",
            channel_key="email",
            sources=[(_INGEST_SOURCE_KIND, str(m.id))],
            tag_ids=tag_ids,
        )
    return len(rows)


async def sync_all_accounts(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connectors: dict[uuid.UUID, EmailConnector] | None = None,
    limit: int = 50,
) -> list[SyncResult]:
    """Per-account fault isolation: one account's failure never aborts
    the others (FR-7)."""
    results: list[SyncResult] = []
    for account in await list_accounts(session, org_id=org_id):
        if account.status is EmailAccountStatus.disabled:
            continue
        try:
            results.append(
                await sync_account(
                    session,
                    org_id=org_id,
                    actor_id=actor_id,
                    account_id=account.id,
                    connector=(connectors or {}).get(account.id),
                    limit=limit,
                )
            )
        except DomainError as exc:
            results.append(
                SyncResult(
                    account_id=account.id,
                    fetched=0,
                    created=0,
                    ok=False,
                    error=str(exc),
                )
            )
    return results


async def list_messages(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID | None = None,
    linked: bool | None = None,
) -> list[EmailMessage]:
    stmt = select(EmailMessage).where(EmailMessage.erased_at.is_(None))
    if account_id is not None:
        stmt = stmt.where(EmailMessage.account_id == account_id)
    if linked is True:
        stmt = stmt.where(EmailMessage.linked_task_id.is_not(None))
    elif linked is False:
        stmt = stmt.where(EmailMessage.linked_task_id.is_(None))
    stmt = stmt.order_by(EmailMessage.received_at.desc())
    return list((await session.execute(stmt)).scalars().all())


async def get_message(
    session: AsyncSession, *, org_id: uuid.UUID, message_id: uuid.UUID
) -> EmailMessage:
    m = (
        await session.execute(
            select(EmailMessage).where(
                EmailMessage.id == message_id,
                # A tombstone (docs/adr/0106) is not a message any more.
                EmailMessage.erased_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if m is None:
        raise NotFoundError(MessageCode.EMAIL_MESSAGE_NOT_FOUND)
    return m


async def get_thread(
    session: AsyncSession, *, org_id: uuid.UUID, thread_id: str
) -> list[EmailMessage]:
    """All messages in a provider thread, oldest first (WS-2). RLS scopes
    to the tenant; ``thread_id`` is the provider's stable conversation id
    (indexed). Lets an agent recall a whole conversation as a unit rather
    than reconstructing it from individual search hits."""
    rows = await session.execute(
        select(EmailMessage)
        .where(EmailMessage.thread_id == thread_id)
        .order_by(EmailMessage.received_at)
    )
    return list(rows.scalars().all())


async def get_thread_for_message(
    session: AsyncSession, *, org_id: uuid.UUID, message_id: uuid.UUID
) -> list[EmailMessage]:
    """The thread containing ``message_id`` (WS-2). Falls back to the lone
    message when the provider gave it no ``thread_id``."""
    msg = await get_message(session, org_id=org_id, message_id=message_id)
    if not msg.thread_id:
        return [msg]
    return await get_thread(session, org_id=org_id, thread_id=msg.thread_id)


async def _claim(
    session: AsyncSession, *, message_id: uuid.UUID, model: type[Note] | type[Task]
) -> tuple[EmailMessage, uuid.UUID | None]:
    """The message, and the note or the task it already became, one of the two
    locked until the transaction ends.

    With a target, the target is what is locked: a merge or a purge of a note
    locks the note and then writes the message's link, so locking the message
    first and then the note to tag it would wait for the merge that waits for
    us (seen as a deadlock answered with a 500 on 2026-12-21). While the target
    is held its link cannot move, and the link is read again once it is held.

    Without one, the message is what is locked, which makes "read the link,
    create only if it is empty" one step. A concurrent call that wrote the
    link while this one waited leaves the first case, so the lock is given
    back (a savepoint rolled back releases it) and the target is locked
    instead. The trigger of migration 0116 holds the same rule for a writer
    that skips this.
    """
    column = EmailMessage.linked_note_id if model is Note else EmailMessage.linked_task_id
    # A tombstone (docs/adr/0106) is no message: it cannot become a
    # note or a task again.
    this = (EmailMessage.id == message_id, EmailMessage.erased_at.is_(None))
    read = select(EmailMessage).where(*this)
    read = read.execution_options(populate_existing=True)
    while True:
        target_id = (await session.execute(select(column).where(*this))).scalar_one_or_none()
        if target_id is None:
            attempt = await session.begin_nested()
            message = (await session.execute(read.with_for_update())).scalar_one_or_none()
            if message is None:
                raise NotFoundError(MessageCode.EMAIL_MESSAGE_NOT_FOUND)
            if getattr(message, column.key) is None:
                await attempt.commit()
                return message, None
            await attempt.rollback()
            continue
        await session.execute(
            select(model.id).where(model.id == target_id).with_for_update(key_share=True)
        )
        message = (await session.execute(read)).scalar_one_or_none()
        if message is None:
            raise NotFoundError(MessageCode.EMAIL_MESSAGE_NOT_FOUND)
        if getattr(message, column.key) == target_id:
            return message, target_id


async def _refuse_trashed(
    session: AsyncSession, model: type[Note] | type[Task], target_id: uuid.UUID
) -> None:
    deleted_at = (
        await session.execute(select(model.deleted_at).where(model.id == target_id))
    ).scalar_one_or_none()
    if deleted_at is None:
        return
    if model is Note:
        raise ConflictError(MessageCode.EMAIL_NOTE_IN_TRASH, note_id=str(target_id))
    raise ConflictError(MessageCode.EMAIL_TASK_IN_TRASH, task_id=str(target_id))


async def _apply_to_existing(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    model: type[Note] | type[Task],
    target_id: uuid.UUID,
    tag_ids: Sequence[uuid.UUID],
    project_tag_id: uuid.UUID | None = None,
    assignee_ids: Sequence[uuid.UUID] = (),
) -> None:
    """Apply a repeat's request to the target the first call made.

    A repeat used to answer with the target and drop its tags, project and
    assignees without saying so. It now gets what it asks for, through the
    target's own doors and under the rule the first call is held to. A
    free-form tag is attached and an assignee is added, both idempotent, so
    a client retrying its first call changes nothing. A client or project
    tag the target already carries is a no-op; one it does not carry is
    refused with ``EMAIL_NOTE_EXISTS`` / ``EMAIL_TASK_EXISTS``, the target's
    id and the tags: on the first call a project contradicting the
    mailbox's is refused, and on a repeat the target's own project is what
    it would contradict. Moving the target to another project is the
    target's own operation, never a side effect of asking the email again.
    """
    entity: Literal["note", "task"] = "note" if model is Note else "task"
    named = await tag_assignment.read_named(
        session, requested=tag_ids, project_tag_id=project_tag_id
    )
    structural = [t for t in (named.client_tag_id, named.project_tag_id) if t is not None]
    if structural:
        junction = (
            select(NoteTag.tag_id).where(NoteTag.note_id == target_id)
            if model is Note
            else select(TaskTag.tag_id).where(TaskTag.task_id == target_id)
        )
        carried = set((await session.execute(junction)).scalars())
        foreign = [str(t) for t in structural if t not in carried]
        if foreign:
            if model is Note:
                raise ConflictError(
                    MessageCode.EMAIL_NOTE_EXISTS, note_id=str(target_id), tag_ids=foreign
                )
            raise ConflictError(
                MessageCode.EMAIL_TASK_EXISTS, task_id=str(target_id), tag_ids=foreign
            )
    for tag_id in named.generic_ids:
        await tag_assignment.attach_generic(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity=entity,
            entity_id=target_id,
            tag_id=tag_id,
        )
    for user_id in dict.fromkeys(assignee_ids):
        await tasks_svc.assign(
            session, org_id=org_id, actor_id=actor_id, task_id=target_id, user_id=user_id
        )


async def email_to_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    message_id: uuid.UUID,
    project_tag_id: uuid.UUID | None = None,
    tag_ids: Sequence[uuid.UUID] = (),
    assignee_ids: Sequence[uuid.UUID] = (),
) -> uuid.UUID:
    """Create a task from a message (FR-7): subject -> title, body ->
    description, with a source link back to the message.

    The caller's tags, the explicit ``project_tag_id`` and the account's
    default tags (WS-1) are one bag resolved ONCE: the task inherits the
    mailbox's client + project, and a caller naming a second project (or
    a client the project contradicts) is refused with a stable code
    instead of landing on whichever tag the junction happened to yield.

    A message becomes one task at most, exactly as it becomes one note at
    most: see :func:`email_to_note` for the rule and its reasons. A repeat's
    free-form tags and assignees are applied to the existing task; a
    project or client it does not already carry is refused with
    ``EMAIL_TASK_EXISTS`` rather than moving the task.
    """
    await require_role(session, org_id, actor_id, Role.member)
    msg, made = await _claim(session, message_id=message_id, model=Task)
    if made is not None:
        await _refuse_trashed(session, Task, made)
        await _apply_to_existing(
            session,
            org_id=org_id,
            actor_id=actor_id,
            model=Task,
            target_id=made,
            tag_ids=tag_ids,
            project_tag_id=project_tag_id,
            assignee_ids=assignee_ids,
        )
        return made
    structural = await tag_assignment.resolve_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        requested=[*tag_ids, *await default_tag_ids(session, msg.account_id)],
        project_tag_id=project_tag_id,
    )
    # A task always resolves a project (no orphan tasks); the None arm
    # is only there because the dataclass models notes too.
    pair = [structural.client_tag_id]
    if structural.project_tag_id is not None:
        pair.append(structural.project_tag_id)
    task = await tasks_svc.create_task(
        session,
        org_id=org_id,
        actor_id=actor_id,
        title=(msg.subject or "(no subject)")[:300],
        description=msg.body_text,
        tag_ids=[*pair, *structural.generic_ids],
        assignee_ids=list(assignee_ids),
    )
    await optimistic_update(
        session,
        EmailMessage,
        pk=msg.id,
        expected_version=msg.version,
        values={"linked_task_id": task.id},
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_message",
        entity_id=msg.id,
        action="to_task",
        diff={"task_id": str(task.id)},
    )
    return task.id


async def email_to_note(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    message_id: uuid.UUID,
    tag_ids: Sequence[uuid.UUID] = (),
) -> uuid.UUID:
    """Create a note from a message (WS-3): subject -> title, body -> text,
    with the account's default tags plus any passed tags, and a back-link
    (``linked_note_id``). Symmetric with :func:`email_to_task`.

    The caller's tags and the account's defaults are resolved ONCE. The
    note used to be created first (stamped with the default "Personal"
    client) and then have the mailbox's real client attached on top,
    which GUARANTEED two client tags on every note from a client-bound
    mailbox; the pair below is now the note's whole structural state.

    A message becomes one note at most (task 638b8b73). A repeated call
    answers with the note the first one made, with the tags it passes
    applied to it under the first call's rule (:func:`_apply_to_existing`):
    a free-form tag is attached, and a project or client the note does not
    already carry is refused with ``EMAIL_NOTE_EXISTS`` rather than moving
    the note. The note is not rewritten from the email. The email row never
    changes after sync, so a difference between the two can only be an
    edit somebody made to the note, which is theirs to keep. A note in the
    trash is refused with ``EMAIL_NOTE_IN_TRASH`` rather than answered or
    replaced: its id would read as absent, and a second note would become a
    duplicate the moment the first is restored. A purged note leaves the
    link NULL (``ON DELETE SET NULL``), and the next call makes a new one.
    A note merged into another is no longer the email's note: the merge
    re-points the link at the target, and the email answers with that. Undoing
    a merge by hand (the source out of the trash, and an earlier revision of
    each note) does not bring the link back: the email keeps answering with
    the note it was merged into, and makes no second one.

    The identity is the message row, (account, provider message id), not
    the RFC ``Message-ID`` header: that header is optional and written by
    the sender, so keying on it would let a crafted email answer with the
    note of another. The cost is stated rather than hidden: the same email
    in two mailboxes of one workspace, or synced again after its account was
    deleted and re-added, is two messages and may become two notes.
    """
    await require_role(session, org_id, actor_id, Role.member)
    msg, made = await _claim(session, message_id=message_id, model=Note)
    if made is not None:
        await _refuse_trashed(session, Note, made)
        await _apply_to_existing(
            session,
            org_id=org_id,
            actor_id=actor_id,
            model=Note,
            target_id=made,
            tag_ids=tag_ids,
        )
        return made
    structural = await tag_assignment.resolve_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="note",
        requested=[*tag_ids, *await default_tag_ids(session, msg.account_id)],
    )
    note = await notes_svc.create_note(
        session,
        org_id=org_id,
        actor_id=actor_id,
        kind=NoteKind.text,
        title=(msg.subject or "(no subject)")[:300],
        text=msg.body_text,
        # Born on the resolved perimeter, so its blobs never need a
        # re-scope: ``set_structural`` below is a no-op whenever the
        # mailbox carries a project, and is what re-points the client
        # for a mailbox bound to a client alone.
        project_id=structural.project_tag_id,
    )
    await tag_assignment.set_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="note",
        entity_id=note.id,
        structural=structural,
        on_create=True,
    )
    for tag_id in structural.generic_ids:
        # RBAC and existence are the caller's gate (require_role above,
        # note created in this transaction), which is what
        # tag_assignment expects of every door.
        await tag_assignment.attach_generic(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="note",
            entity_id=note.id,
            tag_id=tag_id,
            on_create=True,
        )
    await optimistic_update(
        session,
        EmailMessage,
        pk=msg.id,
        expected_version=msg.version,
        values={"linked_note_id": note.id},
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_message",
        entity_id=msg.id,
        action="to_note",
        diff={"note_id": str(note.id)},
    )
    return note.id


async def send_message(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    account_id: uuid.UUID,
    to_addrs: Sequence[str],
    subject: str,
    body_text: str,
    in_reply_to: str | None = None,
    references: str | None = None,
    connector: EmailConnector | None = None,
) -> str:
    await require_role(session, org_id, actor_id, Role.member)
    account = await get_account(session, org_id=org_id, account_id=account_id)
    conn = await _resolve_connector(account, connector)
    sent_id = await conn.send(
        OutgoingMessage(
            to_addrs=list(to_addrs),
            subject=subject,
            body_text=body_text,
            in_reply_to=in_reply_to,
            references=references,
        )
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_account",
        entity_id=account_id,
        action="send",
    )
    return sent_id


async def reply_to_message(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    message_id: uuid.UUID,
    body_text: str,
    connector: EmailConnector | None = None,
) -> str:
    """Reply staying in the thread (In-Reply-To/References, FR-7)."""
    msg = await get_message(session, org_id=org_id, message_id=message_id)
    subject = msg.subject or ""
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}".strip()
    return await send_message(
        session,
        org_id=org_id,
        actor_id=actor_id,
        account_id=msg.account_id,
        to_addrs=[msg.from_addr],
        subject=subject,
        body_text=body_text,
        in_reply_to=msg.message_id,
        references=msg.message_id,
        connector=connector,
    )


# --- WS-4: autonomous responder (enqueue + human-gated review) ---


async def enqueue_pending_drafts(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    account_id: uuid.UUID,
    cap: int = _INGEST_BATCH_CAP,
) -> int:
    """Queue a draft-reply job for each non-bulk message of the account
    that has no job yet (newest first, capped). Idempotent via the UNIQUE
    on ``message_id``. Gated by the caller (per-account ``auto_draft_replies``
    + global ``email_responder_enabled``). Returns the number enqueued."""
    not_jobbed = ~(
        select(EmailResponderJob.id).where(EmailResponderJob.message_id == EmailMessage.id).exists()
    )
    rows = (
        (
            await session.execute(
                select(EmailMessage.id)
                .where(
                    EmailMessage.account_id == account_id,
                    EmailMessage.is_bulk.is_(False),
                    EmailMessage.erased_at.is_(None),
                    not_jobbed,
                )
                .order_by(EmailMessage.received_at.desc())
                .limit(cap)
            )
        )
        .scalars()
        .all()
    )
    for mid in rows:
        session.add(
            EmailResponderJob(
                org_id=org_id, user_id=user_id, message_id=mid, status="pending", on_demand=False
            )
        )
    await session.flush()
    return len(rows)


async def enqueue_draft(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    message_id: uuid.UUID,
) -> uuid.UUID:
    """On-demand: ensure a draft-reply job exists for one message (idempotent
    -- returns the existing job id if already queued). Lets an agent ask the
    responder to draft a specific reply regardless of the per-account flag."""
    await require_role(session, org_id, actor_id, Role.member)
    msg = await get_message(session, org_id=org_id, message_id=message_id)
    existing = (
        await session.execute(
            select(EmailResponderJob).where(EmailResponderJob.message_id == msg.id)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing.id
    job = EmailResponderJob(
        org_id=org_id, user_id=actor_id, message_id=msg.id, status="pending", on_demand=True
    )
    session.add(job)
    await session.flush()
    return job.id


async def get_draft(
    session: AsyncSession, *, org_id: uuid.UUID, job_id: uuid.UUID
) -> EmailResponderJob:
    job = (
        await session.execute(select(EmailResponderJob).where(EmailResponderJob.id == job_id))
    ).scalar_one_or_none()
    if job is None:
        raise NotFoundError(MessageCode.EMAIL_DRAFT_NOT_FOUND)
    return job


async def list_drafts(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    statuses: Sequence[str] = ("drafted",),
) -> list[EmailResponderJob]:
    """The review inbox: responder jobs in the given states (default the
    drafted-but-not-sent ones awaiting a human), newest first."""
    rows = await session.execute(
        select(EmailResponderJob)
        .where(EmailResponderJob.status.in_(list(statuses)))
        .order_by(EmailResponderJob.created_at.desc())
    )
    return list(rows.scalars().all())


async def approve_draft(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    job_id: uuid.UUID,
    body_text: str | None = None,
    connector: EmailConnector | None = None,
) -> str:
    """Approve a drafted reply and SEND it in-thread (the only path that ever
    sends a responder draft). ``body_text`` overrides the stored draft so a
    human can edit before sending. Marks the job ``sent``."""
    await require_role(session, org_id, actor_id, Role.member)
    job = await get_draft(session, org_id=org_id, job_id=job_id)
    if job.status != "drafted":
        raise DomainError(MessageCode.EMAIL_DRAFT_NOT_READY)
    body = (body_text if body_text is not None else job.draft_reply) or ""
    if not body.strip():
        raise DomainError(MessageCode.EMAIL_DRAFT_NOT_READY)
    sent_id = await reply_to_message(
        session,
        org_id=org_id,
        actor_id=actor_id,
        message_id=job.message_id,
        body_text=body,
        connector=connector,
    )
    job.status = "sent"
    job.draft_reply = body
    job.sent_id = sent_id
    job.finished_at = dt.datetime.now(tz=dt.UTC)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_responder_job",
        entity_id=job.id,
        action="approve_draft",
        diff={"sent_id": sent_id},
    )
    return sent_id


async def reject_draft(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    job_id: uuid.UUID,
) -> None:
    """Discard a draft (never sent). Idempotent if already rejected."""
    await require_role(session, org_id, actor_id, Role.member)
    job = await get_draft(session, org_id=org_id, job_id=job_id)
    if job.status == "rejected":
        return
    if job.status == "sent":
        raise DomainError(MessageCode.EMAIL_DRAFT_NOT_READY)
    job.status = "rejected"
    job.finished_at = dt.datetime.now(tz=dt.UTC)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="email_responder_job",
        entity_id=job.id,
        action="reject_draft",
    )
