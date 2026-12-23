"""Credit metering core (docs/adr/0019, FR-15).

The single choke point for cost enforcement (like RBAC). Debits are
idempotent by ``operation_id``; the balance changes under an atomic
check-and-debit (``SELECT ... FOR UPDATE``) so concurrent metered
operations cannot overdraw. Ledger and usage rows are append-only
(DB trigger). Admin grants credits and edits rate cards; a payment
gateway is out of v1.
"""

from __future__ import annotations

import datetime
import json
import math
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.ai_providers import LLMResult
from mycelium_core.concurrency import optimistic_update
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.billing import (
    BillingConfig,
    CostBasis,
    CreditLedger,
    DefaultRateCard,
    LedgerEntryKind,
    RateCard,
    RateUnit,
    StorageKind,
    StorageRate,
    UsageRecord,
    Wallet,
)
from mycelium_core.models.membership import Role
from mycelium_core.services import audit, provider_prices
from mycelium_core.services.economics import EconomicGrant, require_owner, system_grant
from mycelium_core.services.rbac import require_role

# A resolved rate is either the org's own override (RateCard) or the
# fleet-wide default (DefaultRateCard, task 62676443). They share the
# price columns _compute_credits reads, so the metering core treats them
# interchangeably.
RateLike = RateCard | DefaultRateCard

_RATE_UPDATABLE = frozenset(
    {
        "provider",
        "unit",
        "credits_per_input",
        "credits_per_output",
        "markup",
        "is_active",
        "tier",
    }
)


#: Bytes of compact JSON per model token, for the payload-denominated MCP
#: gateway fee and for the usage report that reads the same telemetry.
#:
#: 4 until 2026-09-17, which was a rule of thumb nobody had checked. Measured
#: that day with the cl100k tokenizer over 721 recorded gateway results
#: (1,592,718 bytes, 553,547 tokens) the real ratio is 2.87, so the old
#: constant under-counted by 28% -- and by more on a payload dense in uuids,
#: where a 36-byte id costs ~23 tokens rather than the 9 the rule of thumb
#: predicts.
#:
#: What it does not cover: it is still an estimate, and one taken over ONE
#: corpus of largely Italian prose and JSON from this surface. It is used to
#: size and to bill an estimate, never to reconstruct a provider's own count.
BYTES_PER_TOKEN = 2.87


def estimate_tokens(payload: Any) -> int:
    """Coarse token count of a JSON payload: compact JSON bytes over
    :data:`BYTES_PER_TOKEN`, rounded up. A serialization failure counts as 0,
    because estimation must never break the call it is measuring."""
    try:
        n = len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return 0
    return math.ceil(n / BYTES_PER_TOKEN)


async def get_wallet(session: AsyncSession, org_id: uuid.UUID) -> Wallet:
    """Lazily create the per-org wallet (balance 0)."""
    w = (await session.execute(select(Wallet).where(Wallet.org_id == org_id))).scalar_one_or_none()
    if w is not None:
        return w
    try:
        async with session.begin_nested():
            w = Wallet(org_id=org_id, balance=Decimal(0))
            session.add(w)
            await session.flush()
        await session.refresh(w)  # adopt the Numeric(18,4) scale
        return w
    except IntegrityError:
        return (await session.execute(select(Wallet).where(Wallet.org_id == org_id))).scalar_one()


async def get_billing_config(session: AsyncSession, org_id: uuid.UUID) -> BillingConfig:
    c = (
        await session.execute(select(BillingConfig).where(BillingConfig.org_id == org_id))
    ).scalar_one_or_none()
    if c is not None:
        return c
    try:
        async with session.begin_nested():
            c = BillingConfig(org_id=org_id)
            session.add(c)
            await session.flush()
        await session.refresh(c)  # adopt the Numeric(18,8) scale
        return c
    except IntegrityError:
        return (
            await session.execute(select(BillingConfig).where(BillingConfig.org_id == org_id))
        ).scalar_one()


async def balance(session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID) -> Decimal:
    """The credit balance, for the owner (``services.economics``)."""
    grant = await require_owner(session, org_id=org_id, actor_id=actor_id)
    return await _balance(session, grant=grant, org_id=org_id)


async def _balance(session: AsyncSession, *, grant: EconomicGrant, org_id: uuid.UUID) -> Decimal:
    """The balance, for whoever holds the grant: the owner, or the metering
    path's own check (``system_grant``)."""
    grant.covers(org_id)
    return (await get_wallet(session, org_id)).balance


async def system_spend_since(
    session: AsyncSession, *, grant: EconomicGrant, org_id: uuid.UUID, since: datetime.datetime
) -> Decimal:
    """Total credits the AUTONOMOUS metabolism (actor_kind='system') spent
    in this org since ``since`` (WS-F5). RLS-scoped; the autonomous-budget
    cap sums this so it can pause the system jobs without touching user
    spend. A spend, so it takes the grant: before it did, a member read it
    through the garden's health sensors (task 2d7930d4)."""
    grant.covers(org_id)
    total = (
        await session.execute(
            select(func.coalesce(func.sum(UsageRecord.credits), 0)).where(
                UsageRecord.org_id == org_id,
                UsageRecord.actor_kind == "system",
                UsageRecord.created_at >= since,
            )
        )
    ).scalar_one()
    return Decimal(total)


async def grant_credits(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    amount: Decimal,
    reason: str | None = None,
) -> Decimal:
    """Admin tops up credits (v1 manual grant). Atomic + audited."""
    if amount <= 0:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    await require_role(session, org_id, actor_id, Role.admin)
    await get_wallet(session, org_id)
    locked = (
        await session.execute(select(Wallet).where(Wallet.org_id == org_id).with_for_update())
    ).scalar_one()
    new_balance = locked.balance + amount
    # Pessimistic FOR UPDATE lock (ADR-0019): mutate the locked row
    # directly. The wallet PK is org_id (no surrogate id), so the
    # id-based optimistic_update does not apply here.
    locked.balance = new_balance
    locked.version += 1
    session.add(
        CreditLedger(
            org_id=org_id,
            kind=LedgerEntryKind.grant,
            amount=amount,
            operation_id=None,
            reason=reason,
            balance_after=new_balance,
            created_by=actor_id,
        )
    )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="wallet",
        entity_id=None,
        action="grant",
        diff={"amount": str(amount)},
    )
    return new_balance


async def ensure_credits(session: AsyncSession, *, org_id: uuid.UUID, needed: Decimal) -> None:
    """Cheap pre-check (the authoritative guard is the atomic debit in
    :func:`meter`)."""
    grant = system_grant(org_id, purpose="metering pre-check")
    bal = await _balance(session, grant=grant, org_id=org_id)
    if bal < needed:
        # No figure in the refusal: whoever triggered the call may be any
        # member, and the balance and the price are the owner's
        # (docs/adr/0109). The owner reads both from /billing.
        raise DomainError(MessageCode.INSUFFICIENT_CREDITS)


async def _active_rate_card(session: AsyncSession, model_id: str | None) -> RateLike | None:
    """Resolve the rate for ``model_id``: the org's active override wins,
    else the fleet-wide default (task 62676443, mechanism B). Returns
    None when neither exists; :func:`_is_billable` says what that means."""
    if model_id is None:
        return None
    override = (
        await session.execute(
            select(RateCard).where(RateCard.model_id == model_id, RateCard.is_active.is_(True))
        )
    ).scalar_one_or_none()
    if override is not None:
        return override
    # No per-org card: fall back to the fleet default (no org_id, no RLS,
    # so it is visible inside any tenant session).
    return (
        await session.execute(
            select(DefaultRateCard).where(
                DefaultRateCard.model_id == model_id,
                DefaultRateCard.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()


def _provider_cost(
    call: LLMResult | None,
    *,
    model_id: str | None,
    units_in: Decimal,
    units_out: Decimal,
    rate: RateLike | None,
) -> provider_prices.ProviderCost | None:
    """What the provider charges: read from the call itself, or, for a debit
    stated in bare units, from the provider its rate card names."""
    if call is None:
        if model_id is None or rate is None or rate.unit is not RateUnit.token:
            return None
        call = LLMResult(
            text="",
            tokens_in=int(units_in),
            tokens_out=int(units_out),
            model_id=model_id,
            provider_id=rate.provider,
        )
    return provider_prices.cost_of(call, at=datetime.datetime.now(tz=datetime.UTC))


def _compute_credits(
    *,
    basis: CostBasis,
    units_in: Decimal,
    units_out: Decimal,
    rate: RateLike | None,
    byok_factor: Decimal,
    cost: provider_prices.ProviderCost | None = None,
) -> Decimal:
    """``units_in`` is everything that entered, cache included: a price of our
    own and the BYOK fee are per token, whatever the provider made of it.

    One credit is one unit of the currency of the provider's list, as it has
    been since the first cards were seeded (euros for Scaleway, dollars for
    the others, side by side). An unknown cost on our key charges nothing: the
    model has already answered, and the row says the cost is unknown."""
    if basis is CostBasis.byok:
        return (byok_factor * (units_in + units_out)).quantize(Decimal("0.0001"))
    if rate is not None and (
        basis is CostBasis.local or rate.credits_per_input or rate.credits_per_output
    ):
        raw = units_in * rate.credits_per_input + units_out * rate.credits_per_output
        return raw.quantize(Decimal("0.0001"))
    if cost is None:
        return Decimal(0)
    markup = rate.markup if rate is not None else Decimal(1)
    return (cost.amount * markup).quantize(Decimal("0.0001"))


def _is_billable(basis: CostBasis, rate: RateLike | None, call: LLMResult | None) -> bool:
    """A model call on a hosted key is always recorded, priced or not; any
    other operation needs a rate card."""
    return basis is CostBasis.byok or rate is not None or _is_hosted_call(basis, call)


def _is_hosted_call(basis: CostBasis, call: LLMResult | None) -> bool:
    return call is not None and basis is not CostBasis.local


async def has_price(session: AsyncSession, *, provider: str, model_id: str) -> bool:
    """Whether a call to ``model_id`` on the platform's key can be charged:
    the provider's price is known, or a card states a price of our own, or
    states that it is free (a markup of zero)."""
    if provider_prices.is_priced(provider, model_id):
        return True
    rate = await _active_rate_card(session, model_id)
    return rate is not None and bool(
        rate.credits_per_input or rate.credits_per_output or not rate.markup
    )


async def ensure_affordable(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    call: LLMResult,
    basis: CostBasis,
) -> None:
    """Refuse with ``INSUFFICIENT_CREDITS`` BEFORE a provider is called, on an
    estimate (``call``, with no text), when the wallet could not pay for it.
    A free call (as in :func:`meter_if_billable`) always passes.

    :func:`meter` only refuses AFTER the provider has answered, which is right
    for a person waiting on the answer and wrong for an unattended loop: there
    the provider is paid, the debit is refused, and the next tick does it
    again. This check is advisory -- the atomic debit in :func:`meter` stays
    the authority, so an estimate below the real cost can still end in a
    refusal after the call, once."""
    rate = await _active_rate_card(session, call.model_id)
    if not _is_billable(basis, rate, call):
        return
    cfg = await get_billing_config(session, org_id)
    units_in, units_out = Decimal(call.prompt_tokens), Decimal(call.tokens_out)
    needed = _compute_credits(
        basis=basis,
        units_in=units_in,
        units_out=units_out,
        rate=rate,
        byok_factor=cfg.byok_fee_factor,
        cost=_provider_cost(
            call, model_id=call.model_id, units_in=units_in, units_out=units_out, rate=rate
        ),
    )
    await ensure_credits(session, org_id=org_id, needed=needed)


async def meter_if_billable(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    operation_id: str,
    op: str,
    model_id: str | None = None,
    units_in: Decimal = Decimal(0),
    units_out: Decimal = Decimal(0),
    basis: CostBasis = CostBasis.local,
    call: LLMResult | None = None,
) -> UsageRecord | None:
    """Like ``meter``, but an operation with no rate card that is not a model
    call on a hosted key (:func:`_is_billable`) is FREE (no charge, no row)
    instead of an error. Used for
    embeddings produced by the bundled self-hosted model: memory works
    out of the box, yet is still metered if an org configures an
    embedding rate card. Paid LLM generation must keep using
    ``meter`` (strictly gated)."""
    model_id = call.model_id if call is not None else model_id
    if not _is_billable(basis, await _active_rate_card(session, model_id), call):
        return None
    return await meter(
        session,
        org_id=org_id,
        actor_id=actor_id,
        operation_id=operation_id,
        op=op,
        model_id=model_id,
        units_in=units_in,
        units_out=units_out,
        basis=basis,
        call=call,
    )


async def meter(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    operation_id: str,
    op: str,
    model_id: str | None = None,
    units_in: Decimal = Decimal(0),
    units_out: Decimal = Decimal(0),
    basis: CostBasis = CostBasis.local,
    call: LLMResult | None = None,
) -> UsageRecord:
    """Idempotent metered debit. Re-running the same ``operation_id``
    returns the prior record without charging again. The wallet row is
    locked FOR UPDATE so concurrent meters cannot overdraw.

    A model call passes ``call``, which says the model and every kind of
    token; ``model_id`` and the units are for the other operations."""
    if call is not None:
        model_id = call.model_id
        units_in, units_out = Decimal(call.prompt_tokens), Decimal(call.tokens_out)
    existing = (
        await session.execute(
            select(UsageRecord).where(
                UsageRecord.operation_id == operation_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    rate = await _active_rate_card(session, model_id)
    if not _is_billable(basis, rate, call):
        raise DomainError(MessageCode.RATE_CARD_NOT_FOUND, model_id=model_id or "?")
    cost = (
        None
        if basis is CostBasis.local
        else _provider_cost(
            call, model_id=model_id, units_in=units_in, units_out=units_out, rate=rate
        )
    )
    cfg = await get_billing_config(session, org_id)
    credits = _compute_credits(
        basis=basis,
        units_in=units_in,
        units_out=units_out,
        rate=rate,
        byok_factor=cfg.byok_fee_factor,
        cost=cost,
    )

    await get_wallet(session, org_id)
    locked = (
        await session.execute(select(Wallet).where(Wallet.org_id == org_id).with_for_update())
    ).scalar_one()
    if locked.balance < credits:
        raise DomainError(MessageCode.INSUFFICIENT_CREDITS)
    new_balance = locked.balance - credits
    # Attribute the spend to the actor kind (WS-F5): 'system' for the
    # autonomous metabolism, 'human_*' for user actions. Travels on the
    # session GUC (set by tenant_session), same source as audit.log.
    actor_kind = (
        await session.execute(text("SELECT current_setting('app.current_actor_kind', true)"))
    ).scalar_one() or None
    try:
        async with session.begin_nested():
            # Pessimistic FOR UPDATE lock holds; mutate the locked row
            # (wallet PK is org_id, no surrogate id).
            locked.balance = new_balance
            locked.version += 1
            record = UsageRecord(
                org_id=org_id,
                operation_id=operation_id,
                model_id=model_id,
                op=op,
                basis=basis,
                units_in=units_in,
                units_out=units_out,
                cache_read_tokens=call.cache_read_tokens if call else None,
                cache_write_tokens=call.cache_write_tokens if call else None,
                cache_write_1h_tokens=call.cache_write_1h_tokens if call else None,
                reasoning_tokens=call.reasoning_tokens if call else None,
                provider=call.provider_id if call else (rate.provider if rate and cost else None),
                provider_cost=cost.amount if cost else None,
                provider_cost_currency=cost.currency if cost else None,
                provider_price_source=cost.source if cost else None,
                credits=credits,
                created_by=actor_id,
                actor_kind=actor_kind,
            )
            session.add(record)
            session.add(
                CreditLedger(
                    org_id=org_id,
                    kind=LedgerEntryKind.debit,
                    amount=credits,
                    operation_id=operation_id,
                    reason=op,
                    balance_after=new_balance,
                    created_by=actor_id,
                )
            )
            await session.flush()
    except IntegrityError:
        # Concurrent duplicate of the same operation_id: already metered.
        return (
            await session.execute(
                select(UsageRecord).where(UsageRecord.operation_id == operation_id)
            )
        ).scalar_one()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="usage_record",
        entity_id=record.id,
        action="meter",
        diff={"op": op, "credits": str(credits)},
    )
    return record


# --- Admin: rate cards, storage rates, billing config ---


async def upsert_rate_card(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    model_id: str,
    provider: str,
    values: dict[str, Any] | None = None,
) -> RateCard:
    await require_role(session, org_id, actor_id, Role.admin)
    extra = values or {}
    if set(extra) - _RATE_UPDATABLE:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    existing = (
        await session.execute(select(RateCard).where(RateCard.model_id == model_id))
    ).scalar_one_or_none()
    if existing is None:
        card = RateCard(org_id=org_id, model_id=model_id, provider=provider, **extra)
        session.add(card)
        await session.flush()
        action = "rate_card_create"
        result = card
    else:
        await optimistic_update(
            session,
            RateCard,
            pk=existing.id,
            expected_version=existing.version,
            values={"provider": provider, **extra},
        )
        action = "rate_card_update"
        result = (
            await session.execute(select(RateCard).where(RateCard.id == existing.id))
        ).scalar_one()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="rate_card",
        entity_id=result.id,
        action=action,
    )
    return result


async def list_rate_cards(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> list[RateCard]:
    """The prices the workspace's LLM use is charged at, for the owner
    (``services.economics``)."""
    await require_owner(session, org_id=org_id, actor_id=actor_id)
    return list(
        (await session.execute(select(RateCard).order_by(RateCard.model_id))).scalars().all()
    )


async def set_storage_rate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    kind: StorageKind,
    credits_per_gb_month: Decimal,
) -> StorageRate:
    await require_role(session, org_id, actor_id, Role.admin)
    existing = (
        await session.execute(select(StorageRate).where(StorageRate.kind == kind))
    ).scalar_one_or_none()
    if existing is None:
        row = StorageRate(org_id=org_id, kind=kind, credits_per_gb_month=credits_per_gb_month)
        session.add(row)
        await session.flush()
    else:
        existing.credits_per_gb_month = credits_per_gb_month
        existing.version += 1
        await session.flush()
        row = existing
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="storage_rate",
        entity_id=None,
        action="set",
        diff={"kind": kind.value, "rate": str(credits_per_gb_month)},
    )
    return row


async def set_byok_factor(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    factor: Decimal,
) -> BillingConfig:
    if factor < 0:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    await require_role(session, org_id, actor_id, Role.admin)
    cfg = await get_billing_config(session, org_id)
    # billing_config PK is org_id (no surrogate id); mutate directly.
    cfg.byok_fee_factor = factor
    cfg.version += 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="billing_config",
        entity_id=None,
        action="set_byok_factor",
        diff={"factor": str(factor)},
    )
    return cfg


async def list_ledger(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    limit: int = 100,
    offset: int = 0,
) -> list[CreditLedger]:
    """The credit ledger, for the owner (``services.economics``)."""
    await require_owner(session, org_id=org_id, actor_id=actor_id)
    return list(
        (
            await session.execute(
                select(CreditLedger)
                .order_by(CreditLedger.created_at.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


async def list_usage(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, limit: int = 100
) -> list[UsageRecord]:
    """The metered LLM usage, for the owner (``services.economics``)."""
    await require_owner(session, org_id=org_id, actor_id=actor_id)
    return list(
        (
            await session.execute(
                select(UsageRecord).order_by(UsageRecord.created_at.desc()).limit(limit)
            )
        )
        .scalars()
        .all()
    )
