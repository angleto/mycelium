"""Minimal Anthropic Messages client implementing ``LLMProvider``.

httpx-only (no ``anthropic`` SDK dependency), same shape as
:mod:`mycelium_core.llm_openai`. Anthropic differs from the OpenAI shape in
two ways the adapter absorbs: ``system`` is a top-level field (not a
message role) and ``max_tokens`` is required. Token counts come from the
``usage`` block so the metering seam charges real tokens;
``input_tokens`` there already leaves out what the cache served or stored.
"""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit

from mycelium_core.ai_providers import Endpoint, LLMResult

#: The API requires an output cap; this one when the caller sets none.
_DEFAULT_MAX_TOKENS = 1024


class AnthropicLLM:
    """Concrete ``LLMProvider`` against the Anthropic Messages API."""

    def __init__(
        self,
        at: Endpoint,
        *,
        model: str,
        version: str = "2023-06-01",
        max_tokens: int | None = None,
        timeout: float = 60.0,
        provider_id: str | None = None,
    ) -> None:
        self._at = at
        self._model = model
        self._version = version
        self._max_tokens = max_tokens or _DEFAULT_MAX_TOKENS
        self._timeout = timeout
        self._provider_id = provider_id

    @property
    def model_id(self) -> str:
        return self._model

    @property
    def provider_id(self) -> str | None:
        """Whose price list a call is on: the one stated by whoever built the
        client, else none behind a gateway of this API, which charges what it
        likes."""
        if self._provider_id:
            return self._provider_id
        official = urlsplit(self._at.base_url).hostname == "api.anthropic.com"
        return "anthropic" if official else None

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        payload: dict[str, object] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "messages": [{"role": role, "content": content} for role, content in messages],
        }
        if system:
            payload["system"] = system
        headers = {
            "x-api-key": self._at.key,
            "anthropic-version": self._version,
            "content-type": "application/json",
        }
        async with self._at.client(timeout=self._timeout) as cx:
            r = await cx.post(self._at.url("/v1/messages"), json=payload, headers=headers)
            r.raise_for_status()
            data = r.json()
        # ``content`` is a list of typed blocks; concatenate the text ones.
        blocks = data.get("content") or []
        text = "".join(
            b.get("text") or "" for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        )
        usage = data.get("usage") or {}
        written = int(usage.get("cache_creation_input_tokens") or 0)
        by_lifetime = usage.get("cache_creation") or {}
        written_1h = int(by_lifetime.get("ephemeral_1h_input_tokens") or 0)
        return LLMResult(
            text=text.strip(),
            tokens_in=int(usage.get("input_tokens") or 0),
            tokens_out=int(usage.get("output_tokens") or 0),
            model_id=self._model,
            cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
            cache_write_tokens=max(written - written_1h, 0),
            cache_write_1h_tokens=written_1h,
            provider_id=self.provider_id,
            region=usage.get("inference_geo"),
        )
