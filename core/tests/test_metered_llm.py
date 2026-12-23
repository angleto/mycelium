"""Metering at the LLM seam (task a66ba043).

``MeteredLLM`` charges every ``complete()`` on the per-org basis so no
call site can skip metering: local with no rate card is free, local with
a rate card charges credits_per_*, BYOK charges the byok factor with no
rate card, and the same ``operation_id`` never double-charges.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from sqlalchemy import RowMapping, create_engine, select, text

from mycelium_core.ai_providers import LLMResult
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.billing import CostBasis, UsageRecord
from mycelium_core.services import billing
from mycelium_core.services.auth import signup
from mycelium_core.services.llm_resolver import MeteredLLM


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


class _FixedLLM:
    """Provider returning a fixed label with fixed token counts."""

    model_id = "fake-meter-llm"

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        return LLMResult(text="A short label", tokens_in=3, tokens_out=4, model_id=self.model_id)


async def _usage_count(session: object, operation_id: str) -> int:
    rows = (
        (
            await session.execute(  # type: ignore[attr-defined]
                select(UsageRecord).where(UsageRecord.operation_id == operation_id)
            )
        )
        .scalars()
        .all()
    )
    return len(rows)


async def test_metered_llm_local_without_rate_card_is_free() -> None:
    async with admin_session() as s:
        a = await signup(s, email=_email(), password="pw-strong-123", org_name="MET")
    org, user = a.org_id, a.user_id
    op_id = f"t:{uuid.uuid4().hex}"
    async with tenant_session(str(org), str(user)) as s:
        llm = MeteredLLM(
            _FixedLLM(),
            session=s,
            org_id=org,
            actor_id=user,
            operation_id=op_id,
            basis=CostBasis.local,
        )
        res = await llm.complete(system=None, messages=[("user", "hi")])
        assert res.text == "A short label"
        # No rate card for the model -> free, no usage row, no error.
        assert await _usage_count(s, op_id) == 0


async def test_metered_llm_local_with_rate_card_charges_and_is_idempotent() -> None:
    async with admin_session() as s:
        a = await signup(s, email=_email(), password="pw-strong-123", org_name="MET")
    org, user = a.org_id, a.user_id
    op_id = f"t:{uuid.uuid4().hex}"
    async with tenant_session(str(org), str(user)) as s:
        await billing.upsert_rate_card(
            s,
            org_id=org,
            actor_id=user,
            model_id=_FixedLLM.model_id,
            provider="local",
            values={"credits_per_input": Decimal(1), "credits_per_output": Decimal(1)},
        )
        await billing.grant_credits(s, org_id=org, actor_id=user, amount=Decimal(100))
        llm = MeteredLLM(
            _FixedLLM(),
            session=s,
            org_id=org,
            actor_id=user,
            operation_id=op_id,
            basis=CostBasis.local,
        )
        await llm.complete(system=None, messages=[("user", "hi")])
        rec = (
            await s.execute(select(UsageRecord).where(UsageRecord.operation_id == op_id))
        ).scalar_one()
        assert rec.basis is CostBasis.local
        assert rec.credits == Decimal("7.0000")  # 3 in + 4 out at 1/credit
        assert await billing.balance(s, org_id=org, actor_id=user) == Decimal("93.0000")
        # Re-run the SAME operation_id: idempotent, no second debit.
        await llm.complete(system=None, messages=[("user", "hi")])
        assert await _usage_count(s, op_id) == 1
        assert await billing.balance(s, org_id=org, actor_id=user) == Decimal("93.0000")
        # What the caller reads back is the operation's charge, once.
        assert llm.charged == Decimal("7.0000")


async def test_metered_llm_byok_charges_factor_without_rate_card() -> None:
    async with admin_session() as s:
        a = await signup(s, email=_email(), password="pw-strong-123", org_name="MET")
    org, user = a.org_id, a.user_id
    op_id = f"t:{uuid.uuid4().hex}"
    async with tenant_session(str(org), str(user)) as s:
        await billing.grant_credits(s, org_id=org, actor_id=user, amount=Decimal(1))
        llm = MeteredLLM(
            _FixedLLM(),
            session=s,
            org_id=org,
            actor_id=user,
            operation_id=op_id,
            basis=CostBasis.byok,
        )
        await llm.complete(system=None, messages=[("user", "hi")])
        rec = (
            await s.execute(select(UsageRecord).where(UsageRecord.operation_id == op_id))
        ).scalar_one()
        assert rec.basis is CostBasis.byok
        # Default byok factor 0.0001 x (3 + 4) tokens.
        assert rec.credits == Decimal("0.0007")


class _CallLLM:
    """A provider that answers with a call stated in full."""

    def __init__(self, call: LLMResult) -> None:
        self._call = call
        self.model_id = call.model_id
        self.provider_id = call.provider_id

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        return self._call


async def _record(call: LLMResult, basis: CostBasis, **card: str) -> tuple[UsageRecord, Decimal]:
    """The row a call leaves, and what the wallet of 100 credits has left."""
    async with admin_session() as s:
        a = await signup(s, email=_email(), password="pw-strong-123", org_name="MET")
    org, user = a.org_id, a.user_id
    op_id = f"t:{uuid.uuid4().hex}"
    async with tenant_session(str(org), str(user)) as s:
        if card:
            await billing.upsert_rate_card(
                s,
                org_id=org,
                actor_id=user,
                model_id=call.model_id,
                provider=call.provider_id or "x",
                values={k: Decimal(v) for k, v in card.items()},
            )
        await billing.grant_credits(s, org_id=org, actor_id=user, amount=Decimal(100))
        llm = MeteredLLM(
            _CallLLM(call), session=s, org_id=org, actor_id=user, operation_id=op_id, basis=basis
        )
        await llm.ensure_affordable(tokens_in=call.tokens_in, tokens_out=call.tokens_out)
        await llm.complete(system=None, messages=[("user", "hi")])
        rec = (
            await s.execute(select(UsageRecord).where(UsageRecord.operation_id == op_id))
        ).scalar_one()
        return rec, await billing.balance(s, org_id=org, actor_id=user)


_OPUS = LLMResult(
    text="",
    tokens_in=1_000_000,
    tokens_out=100_000,
    model_id="claude-opus-5-5",
    cache_read_tokens=1_000_000,
    cache_write_tokens=200_000,
    cache_write_1h_tokens=100_000,
    reasoning_tokens=60_000,
    provider_id="anthropic",
)
#: 4 + 0.20 + 0.2 * 5 + 0.1 * 8 + 0.1 * 20, USD, 23 December 2026.
_OPUS_COST = Decimal("8.00")


async def test_a_call_on_our_key_records_every_kind_of_token_and_charges_the_cost() -> None:
    rec, left = await _record(_OPUS, CostBasis.our_key)
    # The whole prompt, cache included: what a price of our own is charged on.
    assert (rec.units_in, rec.units_out) == (Decimal(2_300_000), Decimal(100_000))
    assert (rec.cache_read_tokens, rec.cache_write_tokens) == (1_000_000, 200_000)
    assert (rec.cache_write_1h_tokens, rec.reasoning_tokens) == (100_000, 60_000)
    assert (rec.provider, rec.provider_cost_currency) == ("anthropic", "USD")
    assert rec.provider_cost == _OPUS_COST
    assert rec.provider_price_source and rec.provider_price_source.startswith("genai-prices ")
    assert rec.credits == _OPUS_COST
    assert left == Decimal(100) - _OPUS_COST


async def test_the_markup_of_the_card_multiplies_the_provider_cost() -> None:
    rec, _ = await _record(_OPUS, CostBasis.our_key, markup="2")
    assert rec.provider_cost == _OPUS_COST
    assert rec.credits == _OPUS_COST * 2


async def test_a_price_of_our_own_is_charged_on_the_whole_prompt() -> None:
    call = LLMResult(
        text="",
        tokens_in=500,
        tokens_out=100,
        cache_read_tokens=1_500,
        model_id="gpt-6-luna",
        provider_id="openai",
    )
    rec, _ = await _record(call, CostBasis.our_key, credits_per_input="0.001")
    # What the row shows and what was charged are the same 2,000 tokens.
    assert (rec.units_in, rec.credits) == (Decimal(2_000), Decimal("2.0000"))


async def test_a_card_with_no_price_and_no_markup_is_free() -> None:
    rec, left = await _record(_OPUS, CostBasis.our_key, markup="0")
    assert rec.credits == 0 and left == Decimal(100)
    assert rec.provider_cost == _OPUS_COST


async def test_a_count_that_cannot_be_does_not_lose_the_answer() -> None:
    call = LLMResult(
        text="",
        tokens_in=60,
        tokens_out=5,
        cache_read_tokens=-50,
        model_id="gpt-6-luna",
        provider_id="openai",
    )
    rec, _ = await _record(call, CostBasis.our_key)
    assert rec.provider_cost is None


async def test_a_local_call_is_not_in_the_weekly_share() -> None:
    engine = create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    query = (Path(__file__).parents[2] / "scripts/perf/priced_calls.sql").read_text()
    await _record(_OPUS, CostBasis.our_key)
    counts = []
    for _ in range(2):
        with engine.connect() as conn:
            counts.append(conn.execute(text(query)).mappings().all()[0]["calls"])
        await _record(_OPUS, CostBasis.local, credits_per_input="0.000001")
    engine.dispose()
    assert counts[0] == counts[1]


async def test_a_call_nobody_prices_is_recorded_with_an_unknown_cost() -> None:
    """Before, it left no row at all, so nothing said it had happened."""
    call = LLMResult(
        text="", tokens_in=10, tokens_out=5, model_id="gpt-99-nope", provider_id="openai"
    )
    rec, left = await _record(call, CostBasis.our_key)
    assert rec.provider_cost is None and rec.provider_cost_currency is None
    assert rec.credits == 0 and left == Decimal(100)


async def test_a_call_on_the_workspaces_own_key_records_the_cost_and_pays_the_fee() -> None:
    call = LLMResult(
        text="",
        tokens_in=1_000,
        tokens_out=500,
        cache_read_tokens=8_500,
        model_id="claude-opus-5-5",
        provider_id="anthropic",
    )
    rec, _ = await _record(call, CostBasis.byok)
    assert rec.provider_cost == Decimal("0.0157")  # 0.004 + 0.0017 + 0.01
    # The fee is per token, whatever the provider made of it: 0.0001 x 10,000.
    assert rec.credits == Decimal("1.0000")


async def test_the_weekly_share_of_priced_calls_counts_the_unpriced_ones() -> None:
    query = (Path(__file__).parents[2] / "scripts/perf/priced_calls.sql").read_text()
    # The owner role, as the query asks: the application's sees one workspace.
    engine = create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])

    def this_week() -> RowMapping:
        with engine.connect() as conn:
            return conn.execute(text(query)).mappings().all()[0]

    await _record(_OPUS, CostBasis.our_key)
    before = this_week()
    await _record(
        LLMResult(text="", tokens_in=1, tokens_out=1, model_id="nope", provider_id="openai"),
        CostBasis.our_key,
    )
    after = this_week()
    engine.dispose()
    assert before["week"] == after["week"] and before["with_cost"] >= 1
    assert (after["calls"], after["with_cost"]) == (before["calls"] + 1, before["with_cost"])
