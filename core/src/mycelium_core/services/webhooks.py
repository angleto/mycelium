"""Signed outbound webhooks: invoice state changes (task 2c23e955, ADR-0047)
and workspace events on tasks and notes (task 5cb2e9bd, ADR-0090).

An endpoint has a scope. ``invoices`` binds it to an issuer profile and it
receives the invoice vocabulary; ``workspace`` binds it to the workspace and it
receives :data:`WORKSPACE_EVENT_TYPES`, optionally for some projects only. Both
share everything below: one outbox, one signature, one SSRF guard, one drain.
The destination URL is stored as a Fernet envelope (it can carry a key: an
IFTTT Maker URL ends with one); :func:`endpoint_url` is the only reader.

Design invariants (see the ADR + the design review folded into it):

- **Fiscal safety first.** :func:`enqueue_invoice_event` runs inside a SAVEPOINT
  and swallows every error: a webhook fan-out can NEVER abort the transmit /
  ingest transaction it rides on. A bare INSERT that errors would otherwise poison
  the whole Postgres transaction and roll back the fiscal write.
- **Transactional outbox.** The emit only INSERTs ``webhook_deliveries`` rows
  (frozen payload snapshot) in the same tx as the state change; a decoupled worker
  does the network I/O. So the delivery is durable iff the state change committed,
  and a slow/hostile receiver never touches the request path.
- **At-least-once, idempotent.** ``UNIQUE(endpoint_id, dedupe_key)`` +
  ``ON CONFLICT DO NOTHING`` means the double-fire paths (SdI redelivery, lost-ACK
  reconcile) enqueue once; the receiver dedupes on the stable ``X-Webhook-Id``.
- **Signed + SSRF-guarded.** Each POST carries an HMAC-SHA256 over
  ``{timestamp}.{body}``. The destination is checked at create, for an answer
  the person sees, and again by the transport of every send, which resolves the
  name once and connects to the address it checked
  (``outbound_http.PublicOnlyTransport``): a public name that rebinds to a
  private address between the check and the connection reaches nothing.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.crypto import decrypt_secret, encrypt_secret
from mycelium_core.errors import ConflictError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.invoice import Invoice
from mycelium_core.models.membership import Role
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.webhook import WebhookDelivery, WebhookEndpoint
from mycelium_core.outbound_http import (
    OutboundRefused,
    PublicOnlyTransport,
    Resolve,
    resolve_public,
    sendable,
    system_resolve,
)
from mycelium_core.services import audit
from mycelium_core.services.economics import require_owner
from mycelium_core.services.rbac import require_role

_log = logging.getLogger("mycelium.webhooks")

# --- event vocabulary -------------------------------------------------------

EVENT_TRANSMITTED = "invoice.transmitted"
EVENT_DELIVERED = "invoice.delivered"
EVENT_ACCEPTED = "invoice.accepted"
EVENT_REJECTED = "invoice.rejected"
EVENT_DEEMED_ACCEPTED = "invoice.deemed_accepted"
EVENT_PAYMENT_RECORDED = "invoice.payment_recorded"
VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EVENT_TRANSMITTED,
        EVENT_DELIVERED,
        EVENT_ACCEPTED,
        EVENT_REJECTED,
        EVENT_DEEMED_ACCEPTED,
        EVENT_PAYMENT_RECORDED,
    }
)

# Workspace events (ADR-0090). The names are a public contract, deliberately
# not the audit log's action names: renaming an audit action must never change
# what a receiver sees. ``task.closed`` fires beside ``task.state_changed``
# when the state moved into is terminal, so a receiver that only cares about
# closure needs no state list.
EVENT_TASK_CREATED = "task.created"
EVENT_TASK_STATE_CHANGED = "task.state_changed"
EVENT_TASK_CLOSED = "task.closed"
EVENT_TASK_ASSIGNED = "task.assigned"
EVENT_NOTE_CREATED = "note.created"
WORKSPACE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EVENT_TASK_CREATED,
        EVENT_TASK_STATE_CHANGED,
        EVENT_TASK_CLOSED,
        EVENT_TASK_ASSIGNED,
        EVENT_NOTE_CREATED,
    }
)

SCOPE_INVOICES = "invoices"
SCOPE_WORKSPACE = "workspace"
_EVENTS_BY_SCOPE: dict[str, frozenset[str]] = {
    SCOPE_INVOICES: VALID_EVENT_TYPES,
    SCOPE_WORKSPACE: WORKSPACE_EVENT_TYPES,
}

PAYLOAD_SCHEMA_VERSION = 1
_SECRET_ENTROPY_BYTES = 32
_SECRET_PREFIX = "whsec_"  # noqa: S105 - a public prefix, not a secret


# --- secret + signature -----------------------------------------------------


def _generate_secret() -> str:
    import secrets

    return f"{_SECRET_PREFIX}{secrets.token_urlsafe(_SECRET_ENTROPY_BYTES)}"


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """HMAC-SHA256 hex over ``{timestamp}.{body}`` -- the timestamp is bound in
    so a captured body cannot be replayed under a fresh signature, and the
    receiver rejects a skewed timestamp."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return mac.hexdigest()


# --- the destination, sealed -------------------------------------------------


def url_hint(url: str) -> str:
    """What the app shows of a destination: scheme and host, never the path or
    the query, where a key would sit."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or ''}/…"[:300]


def _seal_url(row: WebhookEndpoint, url: str) -> None:
    row.url = None
    row.url_ciphertext = encrypt_secret(url)
    row.url_sha256 = hashlib.sha256(url.encode()).hexdigest()
    row.url_hint = url_hint(url)


def endpoint_url(row: WebhookEndpoint) -> str:
    """The destination in clear, for the sender only. A row written before
    migration 0047 still has it in ``url`` until :func:`seal_legacy_urls`."""
    if row.url_ciphertext is not None:
        return decrypt_secret(row.url_ciphertext)
    if row.url is None:  # the CHECK ck_webhook_endpoints_url_stored forbids it
        raise RuntimeError(f"webhook endpoint {row.id} has no destination")
    return row.url


async def seal_legacy_urls(session: AsyncSession) -> int:
    """Encrypt every destination still stored in clear. A migration cannot,
    the key belongs to the application; the worker runs this on start, under
    an admin session. Returns the rows sealed."""
    rows = (
        (await session.execute(select(WebhookEndpoint).where(WebhookEndpoint.url.is_not(None))))
        .scalars()
        .all()
    )
    for row in rows:
        if row.url is not None:  # selected on it; narrows the type
            _seal_url(row, row.url)
    await session.flush()
    return len(rows)


# --- SSRF destination guard -------------------------------------------------


async def assert_safe_destination(url: str, *, resolve: Resolve = system_resolve) -> None:
    """Fail-closed URL guard at create and update: an address a request can be
    sent to (``outbound_http.sendable``), HTTPS only, and EVERY resolved
    address public (``outbound_http.is_global_address``, the
    one classifier). It answers the person early; it is not what protects a
    send, because a name can resolve differently later. The send is protected
    by :class:`DefaultSender`'s transport, which connects to what it checked.

    It used to carry a classifier of its own built from ``is_private`` and
    friends, which let through 100.64.0.0/10 (shared address space, where
    Kubernetes clusters commonly put pods) and fec0::/10 (measured 2026-12-05,
    task cb9174a9)."""
    try:
        destination = sendable(url)
    except OutboundRefused as exc:
        _log.info("webhook destination refused at create: %s", exc.reason)
        raise UnprocessableError(
            MessageCode.WEBHOOK_URL_INVALID, detail="not an address a request can be sent to"
        ) from exc
    if destination.scheme != "https":
        raise UnprocessableError(MessageCode.WEBHOOK_URL_INVALID, detail="must be https")
    try:
        # ``raw_host``, the name written in the request, and not ``host``, the
        # decoded one: it is what ``PublicOnlyTransport`` looks up, and the two
        # differ for a name such as ``xn--strae-oqa``. A check of another name
        # than the send's would check nothing; the two change together.
        await resolve_public(
            destination.raw_host.decode("ascii"), destination.port or 443, resolve=resolve
        )
    except OutboundRefused as exc:
        # The reason may name an address: logged, and the person is told only
        # that the destination is not a public one.
        _log.info("webhook destination refused at create: %s", exc.reason)
        raise UnprocessableError(
            MessageCode.WEBHOOK_URL_INVALID, detail="does not resolve to public addresses only"
        ) from exc


# --- sender seam ------------------------------------------------------------


@dataclass(frozen=True)
class SendResult:
    ok: bool
    status_code: int | None = None
    excerpt: str | None = None
    error: str | None = None


@runtime_checkable
class WebhookSender(Protocol):
    async def send(
        self, *, url: str, headers: dict[str, str], body: bytes, timeout_s: float
    ) -> SendResult: ...


class DefaultSender:
    """Reference sender: httpx over :class:`PublicOnlyTransport`, so the
    address a delivery connects to is the address that was checked, in the same
    lookup. ``inner`` and ``resolve`` are the transport's seams: a test passes
    a fake network and a fake resolver and the check in between stays real.
    Redirects are not followed (a redirect is a second, unchecked URL)."""

    def __init__(
        self,
        *,
        inner: httpx.AsyncBaseTransport | None = None,
        resolve: Resolve = system_resolve,
    ) -> None:
        self._inner = inner
        self._resolve = resolve

    async def send(
        self, *, url: str, headers: dict[str, str], body: bytes, timeout_s: float
    ) -> SendResult:
        transport = PublicOnlyTransport(self._inner, resolve=self._resolve)
        try:
            async with httpx.AsyncClient(
                transport=transport, timeout=timeout_s, follow_redirects=False
            ) as client:
                resp = await client.post(sendable(url), content=body, headers=headers)
            excerpt = resp.text[:512] if resp.text else None
            return SendResult(
                ok=200 <= resp.status_code < 300,
                status_code=resp.status_code,
                excerpt=excerpt,
            )
        except OutboundRefused as exc:
            # The reason may name the addresses: logged, not stored in last_error,
            # which the app shows.
            _log.warning("webhook destination refused: %s", exc.reason)
            return SendResult(ok=False, error="unsafe destination: not a public https address")
        except Exception as exc:
            return SendResult(ok=False, error=str(exc)[:512])


_override: Callable[[], WebhookSender] | None = None


def set_webhook_sender_override(fn: Callable[[], WebhookSender] | None) -> None:
    global _override
    _override = fn


def get_sender() -> WebhookSender:
    return _override() if _override is not None else DefaultSender()


# --- payload ----------------------------------------------------------------


def _v(value: object) -> object:
    """Enum -> its value; Decimal/UUID/datetime -> str; else passthrough."""
    if value is None:
        return None
    if hasattr(value, "value") and not isinstance(value, (str, int, bool)):
        return value.value
    if isinstance(value, (uuid.UUID, datetime.datetime)):
        return str(value)
    import decimal

    if isinstance(value, decimal.Decimal):
        return str(value)
    return value


def build_invoice_payload(
    invoice: Invoice, *, event_type: str, occurred_at: datetime.datetime
) -> dict[str, object]:
    """Whitelisted, PII-lean snapshot. No raw XML, no cessionario address/PEC;
    the receiver correlates on ``client_tag_id`` and pulls detail from the REST
    API under its own key if it needs more."""
    number = f"{invoice.series}-{invoice.number}" if invoice.number is not None else None
    return {
        "event": event_type,
        "occurred_at": occurred_at.astimezone(datetime.UTC).isoformat(),
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "invoice": {
            "id": str(invoice.id),
            "number": number,
            "series": invoice.series,
            "year": invoice.year,
            "document_type": _v(invoice.document_type),
            "state": _v(invoice.state),
            "sdi_status": _v(invoice.sdi_status),
            "identificativo_sdi": invoice.identificativo_sdi,
            "buyer_verdict": _v(invoice.buyer_verdict),
            "payment_status": _v(invoice.payment_status),
            "total": _v(invoice.total),
            "client_tag_id": _v(invoice.client_tag_id),
            "issuer_profile_id": str(invoice.issuer_profile_id),
        },
    }


# --- endpoint CRUD (owner-gated) --------------------------------------------


@dataclass(frozen=True)
class EndpointWithSecret:
    endpoint: WebhookEndpoint
    secret: str  # shown exactly once


def _normalize_event_types(event_types: Sequence[str] | None, *, scope: str) -> list[str]:
    if not event_types:
        return []
    unknown = set(event_types) - _EVENTS_BY_SCOPE[scope]
    if unknown:
        raise UnprocessableError(
            MessageCode.WEBHOOK_EVENT_TYPE_INVALID, detail=", ".join(sorted(unknown))
        )
    return sorted(set(event_types))


async def _normalize_projects(
    session: AsyncSession, *, org_id: uuid.UUID, project_tag_ids: Sequence[uuid.UUID] | None
) -> list[uuid.UUID]:
    """Every id must be a project of this workspace; a typo would otherwise be
    a filter that silently matches nothing."""
    if not project_tag_ids:
        return []
    wanted = set(project_tag_ids)
    found = set(
        (
            await session.execute(
                select(Tag.id).where(
                    Tag.org_id == org_id, Tag.kind == TagKind.project, Tag.id.in_(wanted)
                )
            )
        )
        .scalars()
        .all()
    )
    missing = wanted - found
    if missing:
        raise UnprocessableError(
            MessageCode.WEBHOOK_PROJECT_INVALID, detail=", ".join(sorted(map(str, missing)))
        )
    return sorted(wanted, key=str)


async def create_endpoint(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    issuer_profile_id: uuid.UUID | None,
    name: str,
    url: str,
    event_types: Sequence[str] | None = None,
    scope: str = SCOPE_INVOICES,
    project_tag_ids: Sequence[uuid.UUID] | None = None,
) -> EndpointWithSecret:
    """Owner-gated: an endpoint sends workspace data to a third party. Validates
    the URL (https + public unicast), seals it, Fernet-envelopes a fresh signing
    secret, returns the raw secret exactly once."""
    await require_role(session, org_id, actor_id, Role.owner)
    if (scope == SCOPE_INVOICES) != (issuer_profile_id is not None):
        raise UnprocessableError(MessageCode.WEBHOOK_SCOPE_INVALID)
    if scope == SCOPE_INVOICES and project_tag_ids:
        raise UnprocessableError(MessageCode.WEBHOOK_SCOPE_INVALID)
    await assert_safe_destination(url)
    events = _normalize_event_types(event_types, scope=scope)
    projects = await _normalize_projects(session, org_id=org_id, project_tag_ids=project_tag_ids)
    secret = _generate_secret()
    row = WebhookEndpoint(
        org_id=org_id,
        scope=scope,
        issuer_profile_id=issuer_profile_id,
        project_tag_ids=projects,
        created_by=actor_id,
        name=name,
        secret_ciphertext=encrypt_secret(secret),
        event_types=events,
        active=True,
    )
    _seal_url(row, url)
    session.add(row)
    try:
        async with session.begin_nested():
            await session.flush()
    except IntegrityError as exc:
        if "uq_webhook_endpoints_active_url" in str(exc.orig):
            raise ConflictError(MessageCode.WEBHOOK_ENDPOINT_DUPLICATE) from exc
        raise
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="webhook_endpoint",
        entity_id=row.id,
        action="create",
        # The hint, not the URL: the audit log is not where a key may sit.
        diff={
            "scope": scope,
            "url": row.url_hint,
            "event_types": events,
            "project_tag_ids": [str(p) for p in projects],
        },
    )
    return EndpointWithSecret(endpoint=row, secret=secret)


async def list_endpoints(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    issuer_profile_id: uuid.UUID | None = None,
    scope: str | None = None,
) -> list[WebhookEndpoint]:
    stmt = select(WebhookEndpoint).where(WebhookEndpoint.org_id == org_id)
    if scope is not None:
        stmt = stmt.where(WebhookEndpoint.scope == scope)
    if issuer_profile_id is not None:
        stmt = stmt.where(WebhookEndpoint.issuer_profile_id == issuer_profile_id)
    stmt = stmt.order_by(WebhookEndpoint.created_at.desc())
    return list((await session.execute(stmt)).scalars().all())


async def list_invoice_endpoints(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    issuer_profile_id: uuid.UUID,
) -> list[WebhookEndpoint]:
    """An issuer's invoice endpoints, for the owner: what they carry is the
    life of each invoice, its state, payment and total (docs/adr/0109)."""
    await require_owner(session, org_id=org_id, actor_id=actor_id)
    return await list_endpoints(
        session, org_id=org_id, issuer_profile_id=issuer_profile_id, scope=SCOPE_INVOICES
    )


async def invoice_endpoint_in_issuer(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    issuer_profile_id: uuid.UUID,
    endpoint_id: uuid.UUID,
) -> None:
    """The invoice endpoint must belong to the issuer profile, and the
    caller must be the owner, asked first: answered after the lookup, the
    refusal told a member which issuer and endpoint exist. A mismatch is
    404, never a confirmation of an endpoint elsewhere."""
    await require_owner(session, org_id=org_id, actor_id=actor_id)
    found = (
        await session.execute(
            select(WebhookEndpoint.id).where(
                WebhookEndpoint.id == endpoint_id,
                WebhookEndpoint.scope == SCOPE_INVOICES,
                WebhookEndpoint.issuer_profile_id == issuer_profile_id,
            )
        )
    ).scalar_one_or_none()
    if found is None:
        raise NotFoundError(MessageCode.WEBHOOK_ENDPOINT_NOT_FOUND)


async def _get(
    session: AsyncSession, *, org_id: uuid.UUID, endpoint_id: uuid.UUID
) -> WebhookEndpoint:
    row = (
        await session.execute(
            select(WebhookEndpoint).where(
                WebhookEndpoint.id == endpoint_id, WebhookEndpoint.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.WEBHOOK_ENDPOINT_NOT_FOUND)
    return row


async def rotate_secret(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    endpoint_id: uuid.UUID,
    grace_seconds: int = 0,
) -> EndpointWithSecret:
    """Owner-gated. Mint a new signing secret; the previous one keeps verifying
    (dual-sign not needed -- the receiver accepts either) until
    ``previous_secret_expires_at``. A grace of 0 kills the old secret at once."""
    await require_role(session, org_id, actor_id, Role.owner)
    row = await _get(session, org_id=org_id, endpoint_id=endpoint_id)
    new_secret = _generate_secret()
    if grace_seconds > 0:
        row.previous_secret_ciphertext = row.secret_ciphertext
        row.previous_secret_expires_at = datetime.datetime.now(
            tz=datetime.UTC
        ) + datetime.timedelta(seconds=grace_seconds)
    else:
        row.previous_secret_ciphertext = None
        row.previous_secret_expires_at = None
    row.secret_ciphertext = encrypt_secret(new_secret)
    row.version += 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="webhook_endpoint",
        entity_id=row.id,
        action="rotate_secret",
    )
    return EndpointWithSecret(endpoint=row, secret=new_secret)


async def update_endpoint(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    endpoint_id: uuid.UUID,
    name: str | None = None,
    url: str | None = None,
    event_types: Sequence[str] | None = None,
    active: bool | None = None,
    project_tag_ids: Sequence[uuid.UUID] | None = None,
) -> WebhookEndpoint:
    await require_role(session, org_id, actor_id, Role.owner)
    row = await _get(session, org_id=org_id, endpoint_id=endpoint_id)
    if url is not None and hashlib.sha256(url.encode()).hexdigest() != row.url_sha256:
        await assert_safe_destination(url)
        _seal_url(row, url)
    if name is not None:
        row.name = name
    if event_types is not None:
        row.event_types = _normalize_event_types(event_types, scope=row.scope)
    if project_tag_ids is not None:
        if row.scope != SCOPE_WORKSPACE and project_tag_ids:
            raise UnprocessableError(MessageCode.WEBHOOK_SCOPE_INVALID)
        row.project_tag_ids = await _normalize_projects(
            session, org_id=org_id, project_tag_ids=project_tag_ids
        )
    if active is not None:
        row.active = active
    row.version += 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="webhook_endpoint",
        entity_id=row.id,
        action="update",
    )
    return row


async def revoke_endpoint(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, endpoint_id: uuid.UUID
) -> None:
    """Owner-gated. Deactivate + stamp ``revoked_at`` (idempotent). Pending
    deliveries for this endpoint are cancelled so a revoked endpoint stops
    receiving."""
    await require_role(session, org_id, actor_id, Role.owner)
    row = await _get(session, org_id=org_id, endpoint_id=endpoint_id)
    if row.revoked_at is not None:
        return
    row.active = False
    row.revoked_at = datetime.datetime.now(tz=datetime.UTC)
    row.version += 1
    await session.execute(
        text(
            "UPDATE webhook_deliveries SET status='dead', last_error='endpoint revoked' "
            "WHERE endpoint_id = :eid AND status IN ('pending','failed')"
        ),
        {"eid": str(endpoint_id)},
    )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="webhook_endpoint",
        entity_id=row.id,
        action="revoke",
    )


async def purge_endpoint(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, endpoint_id: uuid.UUID
) -> None:
    """Owner-gated HARD delete of an ALREADY-revoked endpoint (mirrors the
    issuer-key purge). Fail-closed on an active endpoint. Deliveries cascade."""
    await require_role(session, org_id, actor_id, Role.owner)
    row = (
        await session.execute(
            select(WebhookEndpoint).where(
                WebhookEndpoint.id == endpoint_id, WebhookEndpoint.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return
    if row.revoked_at is None:
        raise ConflictError(MessageCode.WEBHOOK_ENDPOINT_NOT_REVOKED)
    await session.delete(row)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="webhook_endpoint",
        entity_id=endpoint_id,
        action="purge",
    )


async def list_deliveries(
    session: AsyncSession, *, org_id: uuid.UUID, endpoint_id: uuid.UUID, limit: int = 50
) -> list[WebhookDelivery]:
    rows = (
        (
            await session.execute(
                select(WebhookDelivery)
                .where(WebhookDelivery.org_id == org_id, WebhookDelivery.endpoint_id == endpoint_id)
                .order_by(WebhookDelivery.created_at.desc())
                .limit(max(1, min(limit, 200)))
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


# --- emit (transactional outbox, fiscal-safe) -------------------------------


async def _insert_deliveries(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    endpoints: Sequence[WebhookEndpoint],
    event_type: str,
    payload: dict[str, object],
    dedupe_key: str,
    issuer_profile_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
    entity: str | None = None,
    entity_id: uuid.UUID | None = None,
) -> int:
    """One frozen outbox row per subscribed endpoint, ``ON CONFLICT DO
    NOTHING`` on ``(endpoint_id, dedupe_key)``. The row id is minted here and
    also written into a workspace payload as ``id`` (= ``X-Webhook-Id``), so a
    receiver that cannot read headers (an IFTTT applet, a Zapier Catch Hook)
    still has the key to drop a redelivery. The invoice payload keeps the shape
    ADR-0047 published."""
    max_attempts = get_settings().webhook_max_attempts
    count = 0
    for ep in endpoints:
        if ep.event_types and event_type not in ep.event_types:
            continue
        delivery_id = uuid.uuid4()
        body = {"id": str(delivery_id), **payload} if entity is not None else payload
        res = await session.execute(
            text(
                "INSERT INTO webhook_deliveries "
                "(id, org_id, endpoint_id, issuer_profile_id, event_type, invoice_id, "
                " entity, entity_id, payload_snapshot, payload_schema_version, dedupe_key, "
                " status, attempt_count, max_attempts, next_attempt_at) "
                "VALUES (:id, :org, :eid, :iss, :evt, :inv, :ent, :ent_id, "
                " CAST(:payload AS jsonb), :schema, :dedupe, 'pending', 0, :maxa, now()) "
                "ON CONFLICT (endpoint_id, dedupe_key) DO NOTHING"
            ),
            {
                "id": str(delivery_id),
                "org": str(org_id),
                "eid": str(ep.id),
                "iss": str(issuer_profile_id) if issuer_profile_id else None,
                "evt": event_type,
                "inv": str(invoice_id) if invoice_id else None,
                "ent": entity,
                "ent_id": str(entity_id) if entity_id else None,
                "payload": json.dumps(body),
                "schema": PAYLOAD_SCHEMA_VERSION,
                "dedupe": dedupe_key,
                "maxa": max_attempts,
            },
        )
        count += int(res.rowcount or 0)  # type: ignore[attr-defined]
    return count


async def enqueue_invoice_event(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    invoice: Invoice,
    event_type: str,
    dedupe_key: str,
    occurred_at: datetime.datetime,
) -> int:
    """Fan an invoice event out to every active, subscribed endpoint by
    INSERTing frozen ``webhook_deliveries`` rows in the caller's transaction.

    Wrapped in a SAVEPOINT and swallows ALL errors: a webhook fault must NEVER
    abort the fiscal transmit/ingest write it rides on. Returns the number of
    delivery rows enqueued (0 when disabled, no endpoints, or on any error).
    """
    if not get_settings().webhooks_enabled:
        return 0
    try:
        async with session.begin_nested():
            endpoints = (
                (
                    await session.execute(
                        select(WebhookEndpoint).where(
                            WebhookEndpoint.org_id == org_id,
                            WebhookEndpoint.scope == SCOPE_INVOICES,
                            WebhookEndpoint.issuer_profile_id == invoice.issuer_profile_id,
                            WebhookEndpoint.active.is_(True),
                            WebhookEndpoint.revoked_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if not endpoints:
                return 0
            payload = build_invoice_payload(invoice, event_type=event_type, occurred_at=occurred_at)
            return await _insert_deliveries(
                session,
                org_id=org_id,
                endpoints=endpoints,
                event_type=event_type,
                payload=payload,
                dedupe_key=dedupe_key,
                issuer_profile_id=invoice.issuer_profile_id,
                invoice_id=invoice.id,
            )
    except Exception:
        _log.exception(
            "webhook enqueue failed for invoice=%s event=%s (fiscal tx preserved)",
            invoice.id,
            event_type,
        )
        return 0


@dataclass(frozen=True)
class WorkspaceEvent:
    """What :func:`enqueue_workspace_event` needs once it knows someone listens:
    the payload is built only then, so a workspace with no endpoint pays one
    indexed lookup per write and nothing else."""

    event_type: str
    entity: str
    entity_id: uuid.UUID
    project_tag_id: uuid.UUID | None
    payload: dict[str, object]
    dedupe_key: str


async def enqueue_workspace_event(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    build: Callable[[], Awaitable[Sequence[WorkspaceEvent]]],
) -> int:
    """Fan workspace events out to the active workspace endpoints that
    subscribe to them and, when they filter by project, to the event's project.

    Same safety as the invoice path: a SAVEPOINT, and every error swallowed and
    logged, so a webhook fault never aborts the write that caused the event.
    ``build`` runs only if an endpoint exists; it returns the events (a state
    change into a terminal state is two)."""
    if not get_settings().webhooks_enabled:
        return 0
    try:
        async with session.begin_nested():
            endpoints = (
                (
                    await session.execute(
                        select(WebhookEndpoint).where(
                            WebhookEndpoint.org_id == org_id,
                            WebhookEndpoint.scope == SCOPE_WORKSPACE,
                            WebhookEndpoint.active.is_(True),
                            WebhookEndpoint.revoked_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if not endpoints:
                return 0
            count = 0
            for event in await build():
                listening = [
                    ep
                    for ep in endpoints
                    if not ep.project_tag_ids or event.project_tag_id in ep.project_tag_ids
                ]
                count += await _insert_deliveries(
                    session,
                    org_id=org_id,
                    endpoints=listening,
                    event_type=event.event_type,
                    payload=event.payload,
                    dedupe_key=event.dedupe_key,
                    entity=event.entity,
                    entity_id=event.entity_id,
                )
            return count
    except Exception:
        _log.exception("webhook enqueue failed for a workspace event (write preserved)")
        return 0


# --- delivery worker --------------------------------------------------------


def _backoff_seconds(attempt: int) -> int:
    s = get_settings()
    delay = s.webhook_backoff_base_seconds * int(2 ** max(0, attempt - 1))
    return min(delay, s.webhook_backoff_cap_seconds)


async def deliver_due(
    session: AsyncSession, *, org_id: uuid.UUID, batch: int = 20
) -> tuple[int, int]:
    """One drain pass for a workspace. Reclaims expired leases, then claims a
    bounded batch of due rows (``FOR UPDATE SKIP LOCKED``), sends each, and
    records the outcome with exponential backoff. Returns ``(delivered,
    failed)``. Never raises: a per-row error becomes a failed attempt."""
    s = get_settings()
    now = datetime.datetime.now(tz=datetime.UTC)
    lease_cutoff = now - datetime.timedelta(seconds=s.webhook_delivery_lease_seconds)
    # 1) Reclaim crashed in-flight leases back to retryable.
    await session.execute(
        text(
            "UPDATE webhook_deliveries SET status='failed', "
            "last_error='lease expired; reclaimed' "
            "WHERE org_id = :org AND status='delivering' AND last_attempt_at < :cut"
        ),
        {"org": str(org_id), "cut": lease_cutoff},
    )
    # 2) Claim a batch of due rows.
    claimed = (
        (
            await session.execute(
                select(WebhookDelivery)
                .where(
                    WebhookDelivery.org_id == org_id,
                    WebhookDelivery.status.in_(("pending", "failed")),
                    WebhookDelivery.next_attempt_at <= now,
                )
                .order_by(WebhookDelivery.next_attempt_at)
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    if not claimed:
        return (0, 0)
    # Load the endpoints once (secret + url).
    ep_ids = {d.endpoint_id for d in claimed}
    endpoints = {
        e.id: e
        for e in (
            await session.execute(select(WebhookEndpoint).where(WebhookEndpoint.id.in_(ep_ids)))
        )
        .scalars()
        .all()
    }
    sender = get_sender()
    delivered = 0
    failed = 0
    for d in claimed:
        ep = endpoints.get(d.endpoint_id)
        d.attempt_count += 1
        d.last_attempt_at = now
        if ep is None or ep.revoked_at is not None or not ep.active:
            d.status = "dead"
            d.last_error = "endpoint gone"
            failed += 1
            continue
        d.status = "delivering"
        result = await _attempt(sender, ep, d, timeout_s=float(s.webhook_delivery_timeout_seconds))
        if result.ok:
            d.status = "delivered"
            d.delivered_at = datetime.datetime.now(tz=datetime.UTC)
            d.response_code = result.status_code
            d.response_excerpt = result.excerpt
            d.last_error = None
            delivered += 1
        else:
            d.response_code = result.status_code
            d.response_excerpt = result.excerpt
            d.last_error = result.error or (f"HTTP {result.status_code}")
            if d.attempt_count >= d.max_attempts:
                d.status = "dead"
            else:
                d.status = "failed"
                d.next_attempt_at = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(
                    seconds=_backoff_seconds(d.attempt_count)
                )
            failed += 1
    await session.flush()
    return (delivered, failed)


async def _attempt(
    sender: WebhookSender, ep: WebhookEndpoint, d: WebhookDelivery, *, timeout_s: float
) -> SendResult:
    # No separate pre-check here: the sender's transport checks the address
    # it connects to, which a check done before the send cannot (a name can
    # answer differently the second time it is asked).
    try:
        url = endpoint_url(ep)
    except Exception as exc:
        # The message never repeats the URL: it can carry a key, and
        # last_error is shown in the app.
        return SendResult(ok=False, error=f"unreadable destination ({ep.url_hint}): {exc}"[:512])
    body = json.dumps(d.payload_snapshot, separators=(",", ":")).encode()
    ts = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
    secret = decrypt_secret(ep.secret_ciphertext)
    headers = {
        "content-type": "application/json",
        "user-agent": "mycelium-webhooks/1",
        "x-webhook-id": str(d.id),
        "x-webhook-event": d.event_type,
        "x-webhook-timestamp": str(ts),
        "x-webhook-signature": f"v1={sign(secret, ts, body)}",
    }
    try:
        result = await asyncio.wait_for(
            sender.send(url=url, headers=headers, body=body, timeout_s=timeout_s),
            timeout=timeout_s + 2,
        )
    except TimeoutError:
        return SendResult(ok=False, error="delivery timed out")
    except Exception as exc:
        return SendResult(ok=False, error=str(exc)[:512])
    return result


async def purge_expired_deliveries(session: AsyncSession, *, org_id: uuid.UUID) -> int:
    """Retention: drop terminal (delivered/dead) rows past the window so the
    payload snapshots do not linger. Returns rows deleted."""
    cutoff = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(
        days=get_settings().webhook_delivery_retention_days
    )
    res = await session.execute(
        text(
            "DELETE FROM webhook_deliveries WHERE org_id = :org "
            "AND status IN ('delivered','dead') AND created_at < :cut"
        ),
        {"org": str(org_id), "cut": cutoff},
    )
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


__all__ = [
    "EVENT_ACCEPTED",
    "EVENT_DEEMED_ACCEPTED",
    "EVENT_DELIVERED",
    "EVENT_NOTE_CREATED",
    "EVENT_PAYMENT_RECORDED",
    "EVENT_REJECTED",
    "EVENT_TASK_ASSIGNED",
    "EVENT_TASK_CLOSED",
    "EVENT_TASK_CREATED",
    "EVENT_TASK_STATE_CHANGED",
    "EVENT_TRANSMITTED",
    "SCOPE_INVOICES",
    "SCOPE_WORKSPACE",
    "VALID_EVENT_TYPES",
    "WORKSPACE_EVENT_TYPES",
    "EndpointWithSecret",
    "SendResult",
    "WebhookSender",
    "WorkspaceEvent",
    "assert_safe_destination",
    "build_invoice_payload",
    "create_endpoint",
    "deliver_due",
    "endpoint_url",
    "enqueue_invoice_event",
    "enqueue_workspace_event",
    "get_sender",
    "list_deliveries",
    "list_endpoints",
    "purge_endpoint",
    "purge_expired_deliveries",
    "revoke_endpoint",
    "rotate_secret",
    "seal_legacy_urls",
    "set_webhook_sender_override",
    "sign",
    "update_endpoint",
    "url_hint",
]
