"""What a provider charges for one model call, or that it is not known.

Prices are data, never columns and never migrations: ``genai-prices``
carries the first-party providers (its snapshot ships inside the package,
nothing here opens a connection), and a provider it does not have is added
beside that snapshot below. Updating a price is a change of the locked
version, or of :data:`_SCALEWAY_EUR_PER_MTOK`.

A cost is either right or ``None``. ``None`` means unknown and is never read
as zero: a model nobody prices, a model served by an endpoint that is not the
provider's own (the adapter then names no provider), a residency region
whose multiplier is not known.

Checked on 23 December 2026 against the providers' pages: Claude Opus 5.5 and
Haiku 5.5, both sides of the 100,000 token threshold, equal cell by cell.

What it does not cover: a processing tier chosen in the provider's console
(batch, flex, priority), which the calls of this package never ask for; a
negotiated discount; a price changed after the locked snapshot.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from decimal import Decimal
from functools import cache

import genai_prices
from genai_prices.data import providers as _bundled
from genai_prices.data_snapshot import DataSnapshot
from genai_prices.types import ClauseEquals, ModelInfo, ModelPrice, Provider

from mycelium_core.ai_providers import LLMResult

#: EUR per million tokens (input, output), from Scaleway's
#: model-as-a-service list as read on the date below. The list has no price
#: of its own for cached input, so a cached token costs what input costs.
_SCALEWAY_READ_ON = datetime.date(2026, 12, 7)
_SCALEWAY_EUR_PER_MTOK: tuple[tuple[str, str, str], ...] = (
    ("mistral-medium-3.5-128b", "1.50", "7.50"),
    ("mistral-small-3.2-24b-instruct-2506", "0.15", "0.35"),
    ("gpt-oss-120b", "0.15", "0.60"),
    ("qwen3-235b-a22b-instruct-2507", "0.75", "2.25"),
    ("llama-3.3-70b-instruct", "0.90", "0.90"),
    ("glm-5.3", "1.80", "5.50"),
    ("gemma-4-26b-a4b-it", "0.25", "0.50"),
    ("qwen3.6-35b-a3b", "0.25", "1.50"),
)

#: The currency each provider's list is in. A provider absent here has no
#: price as far as this module is concerned.
_CURRENCY = {"openai": "USD", "anthropic": "USD", "scaleway": "EUR"}

#: What a residency region multiplies every price by. Anthropic: 1.1 for
#: ``us``; the models that predate the option answer ``not_available``. A
#: region missing here makes the cost unknown.
_REGION_MULTIPLIER = {
    None: Decimal(1),
    "global": Decimal(1),
    "not_available": Decimal(1),
    "us": Decimal("1.1"),
}


@dataclass(frozen=True)
class ProviderCost:
    amount: Decimal
    currency: str
    #: Which prices produced ``amount``.
    source: str


@cache
def _snapshot() -> DataSnapshot:
    # A snapshot of our own rather than ``set_custom_snapshot``, which would
    # replace the prices of every other user of the package in the process.
    scaleway = Provider(
        id="scaleway",
        name="Scaleway",
        api_pattern=r"https://api\.scaleway\.ai",
        models=[
            ModelInfo(
                id=model,
                match=ClauseEquals(model),
                prices=ModelPrice(input_mtok=Decimal(cin), output_mtok=Decimal(cout)),
            )
            for model, cin, cout in _SCALEWAY_EUR_PER_MTOK
        ],
    )
    return DataSnapshot(providers=[*_bundled, scaleway], from_auto_update=False)


def _source(provider: str) -> str:
    if provider == "scaleway":
        return f"scaleway list {_SCALEWAY_READ_ON.isoformat()}"
    return f"genai-prices {genai_prices.__version__}"


def cost_of(call: LLMResult, *, at: datetime.datetime) -> ProviderCost | None:
    """What ``call`` cost at the time ``at``, or ``None`` when unknown."""
    currency = _CURRENCY.get(call.provider_id or "")
    multiplier = _REGION_MULTIPLIER.get(call.region)
    if call.provider_id is None or currency is None or multiplier is None:
        return None
    # The package wants totals that include their parts: ``input_tokens`` the
    # cache, ``cache_write_tokens`` the one-hour writes, ``output_tokens`` the
    # reasoning. A long-prompt threshold is read on that same input total,
    # which is how the providers count it.
    try:
        usage = genai_prices.Usage(
            input_tokens=call.prompt_tokens,
            cache_read_tokens=call.cache_read_tokens,
            cache_write_tokens=call.cache_write_tokens + call.cache_write_1h_tokens,
            cache_write_1h_tokens=call.cache_write_1h_tokens,
            output_tokens=call.tokens_out,
        )
        price = _snapshot().calc(usage, call.model_id, call.provider_id, None, at)
    except (LookupError, ValueError):
        # Not listed, or a count that cannot be (negative, from a server that
        # is only compatible): the answer is already paid for and is kept.
        return None
    # A model listed without token prices (speech, moderation) would come out
    # as a cost of zero.
    if price.model_price.input_mtok is None or price.model_price.output_mtok is None:
        return None
    return ProviderCost(
        amount=price.total_price * multiplier,
        currency=currency,
        source=_source(call.provider_id),
    )


def is_priced(provider: str, model: str) -> bool:
    """Whether a call to ``model`` would have a known cost today."""
    call = LLMResult(text="", tokens_in=1, tokens_out=1, model_id=model, provider_id=provider)
    return cost_of(call, at=datetime.datetime.now(tz=datetime.UTC)) is not None
