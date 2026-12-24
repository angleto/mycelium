"""What a provider charges for a call, against its own price page.

The expected figures are worked out by hand from the pages, read on the
date beside each, never from the package under test. The roster test was
observed failing on the roster of 062028bc (23 December 2026): gemma-3-27b-it,
glm-5.2 and mistral-large-3-675b-instruct-2512 had no price here, and the
fleet's rate cards of that revision had none for five of the ten.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest

from mycelium_core.ai_providers import LLMResult
from mycelium_core.services import provider_prices
from mycelium_core.services.scaleway import CURATED_SCALEWAY_MODELS

_AT = datetime.datetime(2026, 12, 23, tzinfo=datetime.UTC)


def _cost(provider: str | None, model: str, **tokens: object) -> provider_prices.ProviderCost:
    cost = _maybe(provider, model, **tokens)
    assert cost is not None
    return cost


def _maybe(
    provider: str | None, model: str, **tokens: object
) -> provider_prices.ProviderCost | None:
    fields: dict[str, object] = {"tokens_in": 0, "tokens_out": 0, **tokens}
    call = LLMResult(text="", model_id=model, provider_id=provider, **fields)  # type: ignore[arg-type]  # the keyword is the field under test
    return provider_prices.cost_of(call, at=_AT)


def test_opus_5_5_charges_each_kind_of_token_at_its_own_price() -> None:
    """Anthropic, 23 December 2026, USD per million: input 4, write 5, one-hour
    write 8, read 0.20, output 20."""
    cost = _cost(
        "anthropic",
        "claude-opus-5-5",
        tokens_in=1_000_000,
        cache_write_tokens=1_000_000,
        cache_write_1h_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        tokens_out=1_000_000,
    )
    assert cost.amount == Decimal("37.20")
    assert cost.currency == "USD"
    assert cost.source.startswith("genai-prices ")


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        # Up to 100,000: input 0.10, read 0.01, output 0.50.
        ({"tokens_in": 100_000, "tokens_out": 1_000}, "0.0105"),
        # Over: 0.50, 0.05, 2.50 on the whole request.
        ({"tokens_in": 200_000, "tokens_out": 1_000}, "0.1025"),
        # What the cache served counts towards the threshold.
        ({"tokens_in": 1_000, "cache_read_tokens": 100_000, "tokens_out": 1_000}, "0.0080"),
    ],
)
def test_haiku_5_5_changes_price_over_100_000_prompt_tokens(
    tokens: dict[str, object], expected: str
) -> None:
    assert _cost("anthropic", "claude-haiku-5-5", **tokens).amount == Decimal(expected)


def test_openai_cached_tokens_are_charged_as_cached() -> None:
    """gpt-6-luna, 23 December 2026: 0.10, cached 0.01, write 0.125, out 0.50."""
    cost = _cost(
        "openai",
        "gpt-6-luna",
        tokens_in=500,
        cache_read_tokens=1_000,
        cache_write_tokens=500,
        tokens_out=10,
    )
    assert cost.amount == Decimal("0.0001275")


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("mistral-small-3.2-24b-instruct-2506", "0.50"),  # 0.15 + 0.35
        ("qwen3-235b-a22b-instruct-2507", "3.00"),  # 0.75 + 2.25
    ],
)
def test_scaleway_is_charged_from_its_list_in_euros(model: str, expected: str) -> None:
    cost = _cost("scaleway", model, tokens_in=1_000_000, tokens_out=1_000_000)
    assert (cost.amount, cost.currency) == (Decimal(expected), "EUR")
    assert cost.source == "scaleway list 2026-12-07"


def test_scaleway_has_no_discount_for_cached_input() -> None:
    model = "mistral-small-3.2-24b-instruct-2506"
    assert (
        _cost("scaleway", model, tokens_in=400, cache_read_tokens=600).amount
        == _cost("scaleway", model, tokens_in=1_000).amount
    )


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("openai", "gpt-99-does-not-exist"),
        ("scaleway", "glm-5.2"),
        ("nobody", "gpt-6-luna"),
        # A gateway of the workspace's own: the model name says nothing
        # about what it charges.
        (None, "gpt-6-luna"),
        # Priced per minute: no token price must not read as a price of zero.
        ("openai", "whisper-1"),
    ],
)
def test_a_model_without_a_price_costs_unknown_and_not_zero(
    provider: str | None, model: str
) -> None:
    assert _maybe(provider, model, tokens_in=1_000, tokens_out=1_000) is None


def test_residency_is_applied_or_makes_the_cost_unknown() -> None:
    def at(region: str | None) -> Decimal | None:
        cost = _maybe("anthropic", "claude-opus-5-5", tokens_in=1_000_000, region=region)
        return cost.amount if cost else None

    assert at(None) == at("global") == Decimal(4)
    assert at("us") == Decimal("4.4")
    assert at("somewhere-new") is None


def test_every_model_the_picker_offers_has_a_provider_price() -> None:
    unpriced = [m for m in CURATED_SCALEWAY_MODELS if not provider_prices.is_priced("scaleway", m)]
    assert not unpriced


def test_the_scaleway_list_names_each_model_once() -> None:
    models = [m for m, _in, _out in provider_prices._SCALEWAY_EUR_PER_MTOK]
    assert len(models) == len(set(models))
