"""The models the resolver falls back to are models the providers serve.

``claude-3-5-haiku-latest`` stayed the fallback for ten months after its
retirement because nothing compared the two. Observed failing, on 23 December
2026, with the two fallback models of 062028bc put back in the resolver.

What it does not cover: a retirement announced after the date of the
reading. The lists are copied by hand from the two pages, so the date is
part of what they say; reading them again is an act of whoever changes a
fallback model.
"""

from __future__ import annotations

from mycelium_core.models.org_llm_provider import LLMProviderKind
from mycelium_core.services import llm_resolver, provider_prices

#: platform.claude.com/docs/en/about-claude/model-deprecations and
#: developers.openai.com/api/docs/deprecations, read on 23 December 2026.
#: Retired, or with a shutdown date announced (gpt-4o-mini: 14 January 2027;
#: claude-opus-4-5: 22 January 2027).
LEAVING = {
    LLMProviderKind.anthropic: (
        "claude-3-",
        "claude-sonnet-4-2",
        "claude-sonnet-4-5",
        "claude-opus-4-1",
        "claude-opus-4-2",
        "claude-opus-4-5",
        "claude-mythos-preview",
    ),
    LLMProviderKind.openai: (
        "gpt-3.5",
        "gpt-4-",
        "gpt-4o-mini",
        "gpt-4o-2024-05-13",
        "gpt-4.1-nano",
        "gpt-5-",
        "o1",
        "o3",
        "o4-mini",
    ),
}
_LEAVING_EXACT = {"gpt-4", "gpt-5"}


def test_no_fallback_model_is_retired_or_leaving() -> None:
    leaving = {
        kind: model
        for kind, model in llm_resolver._DEFAULT_MODEL.items()
        if model.startswith(LEAVING.get(kind, ())) or model in _LEAVING_EXACT
    }
    assert not leaving


def test_the_lists_would_catch_the_models_this_replaced() -> None:
    assert "claude-3-5-haiku-latest".startswith(LEAVING[LLMProviderKind.anthropic])
    assert "gpt-4o-mini".startswith(LEAVING[LLMProviderKind.openai])


def test_every_fallback_model_has_a_provider_price() -> None:
    for kind, model in llm_resolver._DEFAULT_MODEL.items():
        assert provider_prices.is_priced(kind.value, model), model
