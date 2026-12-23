"""Minimal OpenAI Chat Completions client implementing ``LLMProvider``.

httpx-only (no ``openai`` SDK dependency), same shape as
:mod:`mycelium_core.llm_anthropic`. Selected per-org by
``services.llm_resolver.resolve_provider`` when an org configures a
hosted ``openai`` provider; the key is either the org's own (BYOK) or
ours (``settings.openai_api_key``, the "on our key" mode). Token counts
come from the API ``usage`` block so the metering seam (MeteredLLM)
charges real tokens. Scaleway answers in the same shape.
"""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit

import httpx

from mycelium_core.ai_providers import LLMResult

#: The hosts whose calls a price list covers. An OpenAI-compatible server of
#: the workspace's own, or a regional host with a surcharge, is not among
#: them, and what a call to it cost is unknown.
_PRICED_HOSTS = {"api.openai.com": "openai", "api.scaleway.ai": "scaleway"}


class OpenAILLM:
    """Concrete ``LLMProvider`` against the OpenAI Chat Completions API."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        max_tokens: int | None = None,
        timeout: float = 60.0,
        provider_id: str | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        # Optional output cap. Used by the fail-closed key probe to keep the
        # validation call minimal; ``None`` leaves it unset (provider default).
        self._max_tokens = max_tokens
        self._timeout = timeout
        self._provider_id = provider_id

    @property
    def model_id(self) -> str:
        return self._model

    @property
    def provider_id(self) -> str | None:
        """Whose price list a call is on: the one stated by whoever built the
        client, else the one of a known host (:data:`_PRICED_HOSTS`)."""
        return self._provider_id or _PRICED_HOSTS.get(urlsplit(self._base_url).hostname or "")

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        payload_messages: list[dict[str, str]] = []
        if system:
            payload_messages.append({"role": "system", "content": system})
        for role, content in messages:
            payload_messages.append({"role": role, "content": content})
        payload: dict[str, object] = {
            "model": self._model,
            "messages": payload_messages,
            "stream": False,
        }
        if self._max_tokens is not None:
            # OpenAI deprecated ``max_tokens`` and its reasoning models reject
            # it; other servers of this API may know only that name.
            host = urlsplit(self._base_url).hostname or ""
            is_openai = host == "api.openai.com" or host.endswith(".api.openai.com")
            payload["max_completion_tokens" if is_openai else "max_tokens"] = self._max_tokens
        headers = {"Authorization": f"Bearer {self._api_key}"}
        async with httpx.AsyncClient(timeout=self._timeout) as cx:
            r = await cx.post(f"{self._base_url}/chat/completions", json=payload, headers=headers)
            r.raise_for_status()
            data = r.json()
        choices = data.get("choices") or []
        text = ((choices[0] if choices else {}).get("message") or {}).get("content") or ""
        usage = data.get("usage") or {}
        prompt = usage.get("prompt_tokens_details") or {}
        completion = usage.get("completion_tokens_details") or {}
        # ``prompt_tokens`` counts the cached and the written tokens too, and
        # each is billed at one rate only, its own.
        cache_read = int(prompt.get("cached_tokens") or 0)
        cache_write = int(prompt.get("cache_write_tokens") or 0)
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        return LLMResult(
            text=text.strip(),
            tokens_in=max(prompt_tokens - cache_read - cache_write, 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
            model_id=self._model,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            reasoning_tokens=completion.get("reasoning_tokens"),
            provider_id=self.provider_id,
        )
