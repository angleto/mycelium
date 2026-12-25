# ADR-0131: What a provider charges is data, and may be unknown

Status: Proposed (2026-12-23; task e33caea7, branch usage-core-e33caea7;
migration 0128). Amends [ADR-0019](0019-metering-credits-billing.md) (rate
cards no longer hold the provider's cost). Relates to
[ADR-0109](0109-economic-data-leaves-only-through-the-owners-grant.md) (who
reads a cost).

This record decides how a model call's consumption is counted, where the price
a provider charges comes from, what is recorded when nobody knows it, and what
is left to a rate card.

## Context

Measured at 2.6 062028bc:

| what | measured |
|---|---|
| tokens OpenAI served from its cache | counted as input at full price: `prompt_tokens` includes them and the field that tells them apart was not read |
| kinds of token a result could carry | two, input and output; providers bill at least five |
| provider prices | two columns per rate card, written by hand in a migration: two of the five Scaleway prices differed from its list, one below cost |
| models the picker offered with no fleet card | five of ten, the recommended one included; on the platform's key each was charged nothing and left no row |
| fallback Anthropic model | retired ten months earlier, so a valid key configured without a model was refused as invalid |

## Decision

- **One place says what a count means**: `ai_providers.LLMResult`. The prompt is
  split in kinds that do not overlap (plain input, cache read, cache write,
  one-hour cache write); reasoning is a part of the output. An adapter
  translates its provider's `usage` into it.
- **Prices are data** (`services/provider_prices`): the pinned snapshot of
  `genai-prices`, with Scaleway, which it lacks, added beside it from the
  provider's list, dated. Updating a price is a commit that moves the pin or
  the list, not a migration. Nothing is fetched at run time.
- **A cost is right or unknown, never zero.** An unlisted model, an endpoint
  of the workspace's own, a residency region with no known multiplier:
  the row has a NULL cost. `usage_record` keeps the cost, its currency and the
  prices it came from.
- **The platform's key is not given to a model nobody priced.** Choosing one is
  refused unless a card states our own price or that it is free. A workspace
  may use any model with its own key.
- **An LLM call on a hosted key always leaves a row.** When the cost of a call
  on the platform's key still turns out unknown (a model stored before this
  rule, a region with no known multiplier) it is charged nothing and says so;
  `scripts/perf/priced_calls.sql` reads the weekly share of calls with a cost.
- **A rate card holds only what is ours**: a price of our own per unit, or the
  markup on the provider's cost when that price is zero. A markup of zero is a
  free model.
- **The row counts what we charge on**: `units_in` is the whole prompt, and the
  cache columns say which part of it was cached.
- **The Scaleway picker offers only priced models**, held by a test.
- **Key and address are chosen together** (`services/provider_endpoint`): the
  platform's key goes only to the address the operator configured, and is
  charged on its provider's list whatever gateway that address is. A
  workspace's own address comes with its own key, and is reached through
  `outbound_http.PublicOnlyTransport` alone (2026-12-25, task 07f3ba84):
  https, on the public internet, and with no query or fragment to swallow the
  path of a call, judged when it is saved and at every connection. The
  operator's may be a gateway on its own network.
- **A failed key probe says what failed**: the key, the model, or neither.

## Consequences

- One credit stays one unit of the provider's currency, euro and dollar side by
  side, as since the first cards. The currency is now recorded, so a conversion
  can be decided without guessing at old rows.
- A card whose provider cost had been written by hand keeps charging the same,
  as a price of its own (migration 0128).
- Models that were free on the platform's key because nobody had priced them
  are now charged.
- Not covered: a processing tier chosen in the provider's console, a negotiated
  discount, a price changed after the pinned snapshot, a gateway of the
  operator's that charges something else, hosted embeddings, which are still
  charged only where a rate card exists.

## Alternatives rejected

- **More price columns on the rate card** (cache read, writes, tiers): every
  price change stays a hand-written migration, which is how two went wrong.
- **Fetching prices at run time**: the same call would cost differently by the
  minute the process started, and a provider's page would become a dependency.
- **Refusing a call whose price is unknown**: the refusal can only come after
  the provider answered, or stop a workspace for a gap that is ours.
- **Counting an unknown cost as zero**: it is what hid the five models.
