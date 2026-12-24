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
import re
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import String, cast, func, select, update
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from mycelium_core.errors import ConflictError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.api_idempotency import ApiIdempotency
from mycelium_core.models.task import Task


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
        index_where: ColumnElement[bool] = ApiIdempotency.issuer_profile_id.isnot(None)
        principal_predicate = ApiIdempotency.issuer_profile_id == issuer_profile_id
    else:
        index_elements = ["org_id", "actor_id", "endpoint", "idempotency_key"]
        # A client's key, never an executor's step key (migration 0100).
        index_where = ApiIdempotency.actor_id.isnot(None) & ApiIdempotency.task_id.is_(None)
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
                ApiIdempotency.task_id.is_(None),
            )
        )
    ).scalar_one()
    _refuse_erased(existing)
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
    """Keep the answer with its claim. A claim that is no longer there is a
    defect of the transaction that took it (task 3aa8edfe: a step key's
    claim deleted by the round its own call closed answered nothing on the
    repeat); it fails the write rather than commit an effect with no answer."""
    kept = await session.execute(
        update(ApiIdempotency)
        .where(ApiIdempotency.id == row_id)
        .values(response_snapshot=snapshot, invoice_id=invoice_id)
        .returning(ApiIdempotency.id)
    )
    if kept.scalar_one_or_none() is None:
        raise RuntimeError(f"the idempotency claim {row_id} was gone when its answer was kept")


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
    if idempotency_key is None or idempotency_key.startswith(STEP_KEY_PREFIX):
        # A step key is claimed by ``claim_step``, by the surface that opened
        # the write's transaction (MCP's ``step_key_arg``, REST's
        # ``step_keys``); a create claim here would keep a second row for the
        # same call, with no round to end it.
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


#: The executor's step key (task 3aa8edfe, docs/executor-contract.md):
#: ``task:<task id>:round:<round>:step:<step id>:call:<index>``. A key that
#: starts with ``task:`` is a step key or is refused; it never falls back to
#: a client's free-form key, so a mistyped step key cannot lose its round.
#: The task is its full id or the eight-digit short id the MCP surface hands
#: out (ADR-0064), which is all an executor on that surface is ever shown;
#: the claim keeps the key with the full id, so both forms are one key.
STEP_KEY_PREFIX = "task:"
_STEP_KEY = re.compile(
    r"task:(?P<task>[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?)"
    r":round:(?P<round>0|[1-9][0-9]{0,8})"
    r":step:(?P<step>[A-Za-z0-9._-]{1,64})"
    r":call:(?P<call>0|[1-9][0-9]{0,8})"
)


@dataclass(frozen=True, slots=True)
class StepKey:
    """One call of one step of a task's round, as an executor names it."""

    raw: str
    #: The full id, or the short id as written: ``claim_step`` resolves it.
    task: str
    check_round: int
    step: str
    call: int

    def canonical(self, task_id: uuid.UUID) -> str:
        """The key with the task's full id: what the claim is unique on."""
        return f"task:{task_id}:round:{self.check_round}:step:{self.step}:call:{self.call}"


def step_key(raw: str | None) -> StepKey | None:
    """The step key ``raw`` names, or None when it is not one (no key, or a
    client's free-form key). A key with the step prefix that does not parse
    is refused rather than taken for a free-form key."""
    if raw is None or not raw.startswith(STEP_KEY_PREFIX):
        return None
    m = _STEP_KEY.fullmatch(raw)
    if m is None:
        raise UnprocessableError(MessageCode.IDEMPOTENCY_STEP_KEY_INVALID)
    return StepKey(
        raw=raw,
        task=m["task"],
        check_round=int(m["round"]),
        step=m["step"],
        call=int(m["call"]),
    )


def step_key_form(task_id: uuid.UUID, check_round: int) -> str:
    """The form of a step's key in a round of a task, for whoever writes one."""
    return f"{STEP_KEY_PREFIX}{task_id}:round:{check_round}:step:<step>:call:<index>"


async def round_claims(
    session: AsyncSession, *, task_id: uuid.UUID, check_round: int
) -> list[tuple[StepKey, ApiIdempotency]]:
    """The step keys claimed in a round of a task, oldest first, each with its
    claim, whose ``response_snapshot`` is null when it has no outcome on
    record. A free-form key is no step and is left out."""
    claims = await session.scalars(
        select(ApiIdempotency)
        .where(ApiIdempotency.task_id == task_id, ApiIdempotency.check_round == check_round)
        .order_by(ApiIdempotency.created_at, ApiIdempotency.id)
    )
    return [(key, c) for c in claims if (key := step_key(c.idempotency_key)) is not None]


@dataclass(frozen=True, slots=True)
class StepClaim:
    """A step key's claim. ``replayed``: the call was applied before, and
    ``answer`` is what that application answered (JSON null included);
    ``body``: the digest of the body it was applied with, when the surface
    kept one (``record_step``). The caller answers ``step_answer`` and
    applies nothing."""

    row_id: uuid.UUID
    replayed: bool
    answer: Any = None
    body: str | None = None


async def claim_step(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    key: StepKey,
    operation: str,
    request: Any,
) -> StepClaim:
    """Claim one call of a step, in the transaction of the write it keys.

    In this order, each a refusal before anything is applied or answered,
    after a first application of the key still in flight, which is 409 at
    once (``idempotency.in_progress``) rather than waited on:

    1. Possession: the database's own rule (``task_write_refuse_lost``,
       migration 0098) on the task the key names. A worker that lost the
       task is refused a repeat (``task.lease.fence_stale``) instead of being
       served the answer of a write it no longer owns, and a first
       application likewise: an executor writes a step of a task only while
       it holds the task.
    2. The round: a key is applied only in the task's current round of
       verification (``Task.check_round``). A key of the round just closed
       is answered if it was applied, since the call that closes a round
       writes its claim in that round, in the closing transaction, and a
       resumed run repeats it; it is never applied. Any other key is refused
       (``idempotency.round_closed``): applying it again would be the double
       effect this exists to prevent.
    3. The claim, unique on the caller and the key: a repeat with the same
       request answers the first answer; another request under the same key
       is 422.

    ``request`` is what is known of the call when it is claimed. A body the
    surface digests only while the write streams it is not: its digest is
    kept by ``record_step`` and compared on a repeat by ``step_answer``,
    which is the same rule finished once the repeat's body is read.

    ``operation`` and ``request`` are digested together, so the same key on
    another tool is another body. Unlike a client's create, the answer is
    kept whole (``record_step``): a step key is replayed to the same caller
    through the same operation, and a write other than a create has no id
    to answer with."""
    task_id = await _step_task(session, key.task)
    canonical = key.canonical(task_id)
    # A first application still in flight is refused at once, not waited
    # on, and before possession: measured on 2026-12-16 (test_rest_step_keys,
    # the repeat sent while the first upload streams), the repeat otherwise
    # waited first in task_write_refuse_lost (the first transaction holds
    # the lease row it touched) and then on the first's uncommitted claim,
    # holding a pooled connection for as long as the upload ran (up to
    # attachment_stream_max_bytes), so clients retrying on a timeout could
    # drain the pool. The claim's transaction holds this lock until it
    # commits or rolls back; a repeat that cannot take it is the 409 below,
    # and one that takes it after the first committed finds the committed
    # claim and replays.
    # Rejected: lock_timeout 0 on the INSERT, whose failure aborts the
    # transaction and so needs a savepoint around the statement to answer;
    # and the create claims' way (claim_create), which waits on the
    # uncommitted row exactly as this did, its 409 being only for a committed
    # claim with no answer. Covers the claim of one key by one caller; two
    # callers do not share a key (the unique index includes the actor). A
    # lost worker repeating while another session of the same caller applies
    # the key is answered 409 here, and fence_stale once that one ends.
    lock = f"step-claim:{org_id}:{actor_id}:{canonical}"
    if not (
        await session.execute(
            select(func.pg_try_advisory_xact_lock(func.hashtextextended(lock, 0)))
        )
    ).scalar_one():
        raise ConflictError(MessageCode.IDEMPOTENCY_IN_PROGRESS)
    await session.execute(select(func.task_write_refuse_lost(cast(task_id, PG_UUID))))
    current = (
        await session.execute(select(Task.check_round).where(Task.id == task_id))
    ).scalar_one()
    digest = request_digest({"operation": operation, "request": request})
    if key.check_round == current:
        ins = (
            pg_insert(ApiIdempotency)
            .values(
                org_id=org_id,
                actor_id=actor_id,
                endpoint=operation[:64],
                idempotency_key=canonical,
                request_hash=digest,
                task_id=task_id,
                check_round=key.check_round,
            )
            .on_conflict_do_nothing(
                index_elements=["org_id", "actor_id", "idempotency_key"],
                index_where=ApiIdempotency.task_id.isnot(None),
            )
            .returning(ApiIdempotency.id)
        )
        new_id = (await session.execute(ins)).scalar_one_or_none()
        if new_id is not None:
            return StepClaim(row_id=new_id, replayed=False)
    existing = None
    if key.check_round in (current, current - 1):
        # The round just closed keeps its keys until the next one closes
        # (migration 0100): its last call is the one that closed it, and a
        # resumed run repeats it. Answered, never applied: no claim is
        # inserted for a round other than the current one.
        existing = (
            await session.execute(
                select(ApiIdempotency).where(
                    ApiIdempotency.org_id == org_id,
                    ApiIdempotency.actor_id == actor_id,
                    ApiIdempotency.idempotency_key == canonical,
                    ApiIdempotency.task_id.isnot(None),
                )
            )
        ).scalar_one_or_none()
    if existing is None:
        raise UnprocessableError(
            MessageCode.IDEMPOTENCY_ROUND_CLOSED,
            key_round=str(key.check_round),
            task_round=str(current),
        )
    _refuse_erased(existing)
    if existing.request_hash != digest:
        raise UnprocessableError(MessageCode.IDEMPOTENCY_BODY_MISMATCH)
    if existing.response_snapshot is None:
        raise ConflictError(MessageCode.IDEMPOTENCY_IN_PROGRESS)
    kept = existing.response_snapshot
    return StepClaim(
        row_id=existing.id, replayed=True, answer=kept["answer"], body=kept.get("body")
    )


async def _step_task(session: AsyncSession, task: str) -> uuid.UUID:
    """The task a step key names, read in the caller's workspace: a short
    id must name exactly one task, as the MCP surface requires of one in an
    argument (``ID_PREFIX_*``)."""
    if len(task) > 8:
        found = (
            await session.execute(select(Task.id).where(Task.id == uuid.UUID(task)))
        ).scalar_one_or_none()
        if found is None:
            raise NotFoundError(MessageCode.TASK_NOT_FOUND)
        return found
    ids = (
        (await session.execute(select(Task.id).where(cast(Task.id, String).like(f"{task}%"))))
        .scalars()
        .all()
    )
    if not ids:
        raise NotFoundError(MessageCode.ID_PREFIX_UNKNOWN, prefix=task, kinds="task")
    if len(ids) > 1:
        raise UnprocessableError(MessageCode.ID_PREFIX_AMBIGUOUS, prefix=task, count=str(len(ids)))
    return ids[0]


#: What an erasure leaves of a kept answer (docs/adr/0106). No answer has
#: this shape: a step's is under ``answer``, a capture's has the entity's id.
_ERASED = {"erased": "gdpr_erase"}


def _refuse_erased(kept: ApiIdempotency) -> None:
    if kept.response_snapshot == _ERASED:
        raise NotFoundError(MessageCode.IDEMPOTENCY_ANSWER_ERASED)


async def erase_answers(
    session: AsyncSession, *, org_id: uuid.UUID, entity_ids: Collection[uuid.UUID]
) -> int:
    """Forget every kept answer that names one of these: it shows what the
    call wrote (docs/adr/0106). The key stays spent, with neither the answer
    nor the digest of the request, which would confirm a guess of a short
    text: were the row deleted, a repeat of the call would write the text
    again. Returns how many.

    Named by the first eight digits of an id, how the MCP surface shortens
    it. Another id beginning alike forgets an answer too many, and its repeat
    is refused instead of answered."""
    if not entity_ids:
        return 0
    heads = sorted({i.hex[:8] for i in entity_ids})
    done = await session.execute(
        update(ApiIdempotency)
        .where(
            ApiIdempotency.org_id == org_id,
            ApiIdempotency.actor_id.isnot(None),
            cast(ApiIdempotency.response_snapshot, String).regexp_match(
                f"(^|[^0-9a-f])({'|'.join(heads)})([^0-9a-f]|$)"
            ),
        )
        .values(response_snapshot=_ERASED, request_hash=b"")
        .returning(ApiIdempotency.id)
        .execution_options(synchronize_session=False)
    )
    return len(done.scalars().all())


async def record_step(
    session: AsyncSession, claimed: StepClaim, answer: Any, *, body: str | None = None
) -> None:
    """Keep the answer of a step's call with its claim, in the call's
    transaction, so the claim and the effect commit or vanish together.
    ``answer`` must be JSON already: the surface that rendered it knows.
    ``body``: the digest of a body the claim's ``request`` did not hold,
    taken as the write read it."""
    snapshot: dict[str, Any] = {"answer": answer}
    if body is not None:
        snapshot["body"] = body
    await store(session, row_id=claimed.row_id, snapshot=snapshot)


def json_body_digest(value: Any) -> str:
    """The digest a JSON body is compared by, under a step key: of the value
    in the canonical form ``request_digest`` gives an MCP call's arguments,
    so a resend that orders the keys or spaces the text otherwise is the same
    request on REST as it is on MCP. Measured on 2026-12-16
    (test_rest_step_keys, the body resent reordered and reindented): a
    digest of the bytes refused it as another request."""
    return "json:" + request_digest(value).hex()


def step_answer(claimed: StepClaim, *, body: str | None = None) -> Any:
    """The answer a repeat receives: the first application's, when the
    repeat's body (``body``, its digest, None where the claim's request held
    the whole call) is the one that application kept; another body under the
    same key is another request, refused as ``claim_step`` refuses one."""
    if claimed.body != body:
        raise UnprocessableError(MessageCode.IDEMPOTENCY_BODY_MISMATCH)
    return claimed.answer


__all__ = [
    "KEY_MAX_CHARS",
    "STEP_KEY_PREFIX",
    "Claim",
    "CreateClaim",
    "StepClaim",
    "StepKey",
    "attach_invoice",
    "claim",
    "claim_create",
    "claim_step",
    "json_body_digest",
    "record_created",
    "record_step",
    "request_digest",
    "step_answer",
    "step_key",
    "store",
]
