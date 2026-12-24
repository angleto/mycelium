"""The key probe blames the key only when the provider refused the key.

The defect: every failure of the probe became ``provider.key_invalid``, and
the fallback Anthropic model it asked for had been retired on 19 February
2026, so a valid key configured without a model was refused. The first test
answers as the provider does for each model. Observed failing on 062028bc
(23 December 2026) with ``PROVIDER_KEY_INVALID``.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.org_llm_provider import LLMProviderKind
from mycelium_core.services import llm_resolver

_ANTHROPIC = "https://api.anthropic.com/v1/messages"
_OPENAI = "https://api.openai.com/v1/chat/completions"
_SCALEWAY = "https://api.scaleway.ai/v1/chat/completions"

#: Read on 23 December 2026 in the provider's model deprecations page.
_RETIRED = ("claude-3-5-haiku", "claude-3-haiku", "claude-3-7-sonnet")


def _anthropic_answer(request: httpx.Request) -> httpx.Response:
    model = json.loads(request.content)["model"]
    if model.startswith(_RETIRED):
        return httpx.Response(
            404, json={"type": "error", "error": {"type": "not_found_error", "message": model}}
        )
    return httpx.Response(
        200,
        json={
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    )


async def _refusal(kind: LLMProviderKind, model: str | None = "some-model") -> DomainError:
    with pytest.raises(DomainError) as exc:
        await llm_resolver._probe_provider_key(kind, key="k", model=model, base_url=None)
    return exc.value


@respx.mock
async def test_a_valid_anthropic_key_without_a_model_is_accepted() -> None:
    respx.post(_ANTHROPIC).mock(side_effect=_anthropic_answer)
    await llm_resolver._probe_provider_key(
        LLMProviderKind.anthropic, key="valid", model=None, base_url=None
    )


@respx.mock
async def test_a_model_the_provider_does_not_have_is_not_a_bad_key() -> None:
    respx.post(_ANTHROPIC).mock(side_effect=_anthropic_answer)
    err = await _refusal(LLMProviderKind.anthropic, "claude-3-5-haiku-latest")
    assert err.code is MessageCode.PROVIDER_MODEL_NOT_FOUND
    assert err.params["model"] == "claude-3-5-haiku-latest"


@respx.mock
async def test_scaleway_says_a_missing_model_with_422() -> None:
    respx.post(_SCALEWAY).mock(
        return_value=httpx.Response(422, json={"error": {"message": "MODEL NOT FOUND"}})
    )
    err = await _refusal(LLMProviderKind.scaleway)
    assert err.code is MessageCode.PROVIDER_MODEL_NOT_FOUND


@respx.mock
@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_key_is_a_bad_key(status: int) -> None:
    respx.post(_OPENAI).mock(return_value=httpx.Response(status, json={"error": {}}))
    assert (await _refusal(LLMProviderKind.openai)).code is MessageCode.PROVIDER_KEY_INVALID


@respx.mock
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}}),
        httpx.Response(400, json={"error": {"code": "unsupported_parameter"}}),
        httpx.ConnectError("down"),
    ],
)
async def test_any_other_failure_blames_neither(answer: httpx.Response | Exception) -> None:
    route = respx.post(_OPENAI)
    if isinstance(answer, Exception):
        route.mock(side_effect=answer)
    else:
        route.mock(return_value=answer)
    assert (await _refusal(LLMProviderKind.openai)).code is MessageCode.PROVIDER_CHECK_FAILED


@respx.mock
async def test_the_openai_probe_limits_output_with_the_parameter_its_models_accept() -> None:
    """``max_tokens`` is deprecated on Chat Completions and rejected by
    reasoning models (API reference read on 23 December 2026)."""
    route = respx.post(_OPENAI).mock(
        return_value=httpx.Response(200, json={"choices": [], "usage": {}})
    )
    await llm_resolver._probe_provider_key(
        LLMProviderKind.openai, key="k", model=None, base_url=None
    )
    sent = json.loads(route.calls.last.request.content)
    assert "max_completion_tokens" in sent and "max_tokens" not in sent
