"""What a model call consumed, read from the provider's own answer.

The defect these were written for: OpenAI's ``prompt_tokens`` includes the
tokens it served from its cache, and the adapter read that total as input
at full price. Observed failing on 062028bc (23 December 2026): there
``LLMResult`` has no cache fields and the OpenAI adapter reports the whole
prompt as ``tokens_in``.
"""

from __future__ import annotations

import pytest
import respx
from httpx import Response

from mycelium_core.ai_providers import Endpoint, LLMResult
from mycelium_core.llm_anthropic import AnthropicLLM
from mycelium_core.llm_openai import OpenAILLM


async def _openai(usage: dict[str, object], **kw: str) -> LLMResult:
    base = kw.get("base_url", "https://api.openai.com/v1")
    with respx.mock:
        respx.post(f"{base}/chat/completions").mock(
            return_value=Response(
                200, json={"choices": [{"message": {"content": "ok"}}], "usage": usage}
            )
        )
        return await OpenAILLM(
            Endpoint(key="k", base_url=base, public_only=False), model="gpt-6-luna"
        ).complete(system=None, messages=[("user", "hi")])


async def _anthropic(usage: dict[str, object]) -> LLMResult:
    with respx.mock:
        respx.post("https://api.anthropic.com/v1/messages").mock(
            return_value=Response(
                200, json={"content": [{"type": "text", "text": "ok"}], "usage": usage}
            )
        )
        return await AnthropicLLM(
            Endpoint(key="k", base_url="https://api.anthropic.com", public_only=False),
            model="claude-haiku-5-5",
        ).complete(system=None, messages=[("user", "hi")])


async def test_openai_cached_and_written_tokens_are_not_full_price_input() -> None:
    res = await _openai(
        {
            "prompt_tokens": 2000,
            "completion_tokens": 300,
            "prompt_tokens_details": {"cached_tokens": 1500, "cache_write_tokens": 100},
            "completion_tokens_details": {"reasoning_tokens": 200},
        }
    )
    assert res.tokens_in == 400
    assert res.cache_read_tokens == 1500
    assert res.cache_write_tokens == 100
    assert res.prompt_tokens == 2000
    # Reasoning is inside the output, never on top of it.
    assert (res.tokens_out, res.reasoning_tokens) == (300, 200)


async def test_scaleway_answers_follow_the_same_semantics() -> None:
    res = await _openai(
        {
            "prompt_tokens": 2000,
            "completion_tokens": 3,
            "prompt_tokens_details": {"cached_tokens": 1500},
        },
        base_url="https://api.scaleway.ai/v1",
    )
    assert (res.tokens_in, res.cache_read_tokens) == (500, 1500)


@pytest.mark.parametrize("details", [None, {}, {"cached_tokens": None}])
async def test_openai_without_cache_details_is_all_input(details: object) -> None:
    res = await _openai(
        {"prompt_tokens": 11, "completion_tokens": 5, "prompt_tokens_details": details}
    )
    assert (res.tokens_in, res.cache_read_tokens, res.cache_write_tokens) == (11, 0, 0)


async def test_anthropic_reports_cache_reads_and_each_write_lifetime() -> None:
    res = await _anthropic(
        {
            "input_tokens": 20,
            "output_tokens": 8,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 700,
            "cache_creation": {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 400},
            "inference_geo": "us",
        }
    )
    # Anthropic's input_tokens already leaves the cache out.
    assert res.tokens_in == 20
    assert res.cache_read_tokens == 1000
    assert (res.cache_write_tokens, res.cache_write_1h_tokens) == (300, 400)
    assert res.prompt_tokens == 1720
    assert res.region == "us"


async def test_anthropic_writes_without_the_split_are_the_default_lifetime() -> None:
    res = await _anthropic(
        {"input_tokens": 20, "output_tokens": 8, "cache_creation_input_tokens": 700}
    )
    assert (res.cache_write_tokens, res.cache_write_1h_tokens) == (700, 0)
