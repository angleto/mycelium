"""Atomic idempotency claim for operations that must not repeat.

Built for the public Invoice API (task 19b7e874) and widened to the capture
endpoints, which is the other place a repeat is not merely untidy: a create
that timed out has an UNKNOWN outcome, and a client cannot tell "it never
arrived" from "it arrived and the answer was lost". Without a claim, the only
honest thing such a client can offer is "go and look", and the only dishonest
one is a retry button that duplicates work.

Two principals, exactly one per claim: an ``issuer_profile_id`` for the invoice
API, or an ``actor_id`` -- a person acting in a workspace -- whose key also
carries ``org_id``.

The claim is an ``INSERT ... ON CONFLICT DO NOTHING`` on the principal's
partial unique index, run in the SAME transaction as the mutation, so a retry
never files a second fiscal document nor creates a second task:

- first caller: the insert succeeds (``is_new``); it does the mutation, stores the
  response snapshot, and commits.
- a concurrent retry with the same key: its insert blocks on the unique index
  until the first commits, then sees the conflict (0 rows) and the committed row
  with its snapshot -> it REPLAYS instead of mutating.

A reuse of the key with a different request body is a 422; a claim that exists but
has no snapshot yet (a still-in-flight or crashed sibling) is a 409 -- UNLESS the
claim already carries its invoice: the two-phase transmit (ADR-0046) commits the
claim together with the pre-dispatch invoice state, so a snapshot-less claim with
an ``invoice_id`` marks an unsettled DISPATCH, not a live sibling. The retry then
RESUMES the same invoice's transmission (``resume_invoice_id``) instead of failing
or composing a duplicate; the invoice-level dispatch lease arbitrates concurrency.

The actor principal serves the creates every surface offers a person or an
agent: a task, a note, a task comment and a memory blob (task 35f3f3a9). The
claim lives HERE, in the service layer, and the service function of each create
takes the key, so REST, MCP and the CLI share one claim, one digest and one
answer, and a surface added tomorrow cannot be the one without it. Measured on
2.6 at c25732d6 before the move: the claim lived in the REST routers, and the
MCP ``create_task``, ``create_note``, ``add_comment`` and ``memory_write`` had
no key at all, so an agent retrying after a timeout filed a second object.

What an actor claim stores is the id of what it created, not the rendered
answer. Rejected, the snapshot of the response, which is what the routers kept
before: an answer is rendered for a caller (the economic fields go through the
caller's grant, the replay of a task had to re-derive ``monetary_cost`` for
that reason), and the same create reached through two surfaces renders two
different shapes. Replaying the id answers the question a retrying caller asks,
"did it happen, and which is it", with the object as it stands now, rendered by
whichever surface asked. What this does not cover: a create whose object was
deleted between the first answer and the retry is answered as absent, not with
a ghost of the deleted object; and a row has no expiry, because nothing purges
``api_idempotency`` (measured: no reader of the table outside this module and
its migrations), so a key is good for as long as the row lives.

The digest is over the arguments of the SERVICE call, taken by the service
itself, so the same request through REST and through MCP hashes the same, and a
retry across surfaces replays rather than conflicting.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.api_idempotency import ApiIdempotency


def request_digest(payload: Any) -> bytes:
    """Stable sha256 of the request, key-order-independent, so a semantically
    identical retry hashes the same and a materially different body does not."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).digest()


@dataclass(frozen=True, slots=True)
class Claim:
    is_new: bool
    # Every leg names its row: the new claim, the replayed one, the resumed one.
    row_id: uuid.UUID
    replay: dict[str, Any] | None
    # Set when a prior attempt with this key committed its pre-dispatch state
    # but never settled (ADR-0046): the caller must RESUME transmitting this
    # invoice instead of re-executing the mutation from scratch.
    resume_invoice_id: uuid.UUID | None = None


async def claim(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    endpoint: str,
    idempotency_key: str,
    request_hash: bytes,
    issuer_profile_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
) -> Claim:
    """Exactly one principal. Passing both, or neither, is a programming
    error rather than a request the caller could fix, so it raises here
    instead of reaching the database CHECK that also forbids it."""
    if (issuer_profile_id is None) == (actor_id is None):
        raise ValueError("claim needs exactly one of issuer_profile_id or actor_id")

    # Each principal has its own PARTIAL unique index, and the conflict
    # target has to name the same predicate or Postgres cannot match the
    # index -- an omission that does not error, it just never conflicts,
    # which would silently deduplicate nothing.
    if issuer_profile_id is not None:
        index_elements = ["issuer_profile_id", "endpoint", "idempotency_key"]
        index_where = ApiIdempotency.issuer_profile_id.isnot(None)
        principal_predicate = ApiIdempotency.issuer_profile_id == issuer_profile_id
    else:
        index_elements = ["org_id", "actor_id", "endpoint", "idempotency_key"]
        index_where = ApiIdempotency.actor_id.isnot(None)
        principal_predicate = ApiIdempotency.actor_id == actor_id

    ins = (
        pg_insert(ApiIdempotency)
        .values(
            org_id=org_id,
            issuer_profile_id=issuer_profile_id,
            actor_id=actor_id,
            endpoint=endpoint,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        .on_conflict_do_nothing(index_elements=index_elements, index_where=index_where)
        .returning(ApiIdempotency.id)
    )
    new_id = (await session.execute(ins)).scalar_one_or_none()
    if new_id is not None:
        return Claim(is_new=True, row_id=new_id, replay=None)
    existing = (
        await session.execute(
            select(ApiIdempotency).where(
                principal_predicate,
                ApiIdempotency.org_id == org_id,
                ApiIdempotency.endpoint == endpoint,
                ApiIdempotency.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one()
    if existing.request_hash != request_hash:
        raise UnprocessableError(MessageCode.IDEMPOTENCY_BODY_MISMATCH)
    if existing.response_snapshot is None:
        if existing.invoice_id is not None:
            # The prior attempt's pre-dispatch commit (ADR-0046) persisted the
            # claim with its invoice: resume that invoice's transmission (the
            # dispatch lease 409s a still-live sibling; an expired one retries).
            return Claim(
                is_new=False,
                row_id=existing.id,
                replay=None,
                resume_invoice_id=existing.invoice_id,
            )
        raise ConflictError(MessageCode.IDEMPOTENCY_IN_PROGRESS)
    return Claim(is_new=False, row_id=existing.id, replay=existing.response_snapshot)


async def attach_invoice(
    session: AsyncSession, *, row_id: uuid.UUID, invoice_id: uuid.UUID
) -> None:
    """Bind the claim to its invoice BEFORE the dispatch, so the pre-dispatch
    commit (ADR-0046 phase 1) persists the pair atomically and a retry after
    a crash/unsettled dispatch can resume instead of double-composing."""
    await session.execute(
        update(ApiIdempotency).where(ApiIdempotency.id == row_id).values(invoice_id=invoice_id)
    )


async def store(
    session: AsyncSession,
    *,
    row_id: uuid.UUID,
    snapshot: dict[str, Any],
    invoice_id: uuid.UUID | None = None,
) -> None:
    await session.execute(
        update(ApiIdempotency)
        .where(ApiIdempotency.id == row_id)
        .values(response_snapshot=snapshot, invoice_id=invoice_id)
    )


#: Longest key a caller may send: the column's width. A longer one is a
#: client error at the boundary rather than a truncation in the database.
KEY_MAX_CHARS = 255


@dataclass(frozen=True, slots=True)
class CreateClaim:
    """A create's claim on its key. ``created_id`` is set when the key was
    already used for this same request and the create is a REPLAY: the
    service returns that object instead of creating a second one."""

    row_id: uuid.UUID
    created_id: uuid.UUID | None


async def claim_create(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    operation: str,
    idempotency_key: str | None,
    request: dict[str, Any],
) -> CreateClaim | None:
    """Claim a create for an actor, when the caller sent a key.

    ``None`` means no key: the ordinary behaviour, which every caller that
    exists keeps. A key is optional on these creates, unlike the invoice API
    where it is required, because the clients that cannot lose a create are
    the ones that retry, and they are the ones that send it.

    ``request`` is the service call's own arguments, so the same key reused
    for a different request is refused (422) instead of answered with a
    result belonging to another question; a sibling still in flight is 409."""
    if idempotency_key is None:
        return None
    if not idempotency_key.strip() or len(idempotency_key) > KEY_MAX_CHARS:
        raise UnprocessableError(MessageCode.IDEMPOTENCY_KEY_INVALID, max_chars=str(KEY_MAX_CHARS))
    claimed = await claim(
        session,
        org_id=org_id,
        actor_id=actor_id,
        endpoint=operation,
        idempotency_key=idempotency_key,
        request_hash=request_digest(request),
    )
    created = (
        uuid.UUID(str(claimed.replay["id"]))
        if claimed.replay is not None and "id" in claimed.replay
        else None
    )
    return CreateClaim(row_id=claimed.row_id, created_id=created)


async def record_created(
    session: AsyncSession, claimed: CreateClaim | None, created_id: uuid.UUID
) -> None:
    """Bind the claim to what it created, in the create's transaction, so a
    retry finds the object rather than a claim with no outcome."""
    if claimed is None:
        return
    await store(session, row_id=claimed.row_id, snapshot={"id": str(created_id)})


__all__ = [
    "KEY_MAX_CHARS",
    "Claim",
    "CreateClaim",
    "attach_invoice",
    "claim",
    "claim_create",
    "record_created",
    "request_digest",
    "store",
]
