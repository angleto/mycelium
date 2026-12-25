"""LLM / STT / TTS provider abstractions (docs/adr/0012, 0020).

One pattern, three seams: a Protocol + neutral DTO + injectable
factory each, like the embedder and the email connector. Production
plugs local speech models (lazily imported optional extras); the LLM seam
has none: ``LocalLLM`` is a stub that refuses, and a workspace's model is
its hosted provider (``services.llm_resolver``). CI injects deterministic
fakes. Every processing call is metered (ADR-0019);
capture is not.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

import httpx

from mycelium_core.outbound_http import OutboundRefused, PublicOnlyTransport


def is_base(address: str) -> bool:
    """Whether a path can be added to the end of ``address``. After a "?" or a
    "#" it would be part of the query or of the fragment, and the request would
    go to whatever path comes before."""
    return "?" not in address and "#" not in address


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Where a hosted model is called, with which key, and what the address
    may be. ``services.provider_endpoint`` is the one place that makes them.

    Every hosted client takes one and opens its connections with
    :meth:`client`, so none can reach an address a workspace chose without the
    check: ``public_only`` has no default, and whoever builds one says who
    chose the address."""

    key: str = field(repr=False)
    base_url: str
    public_only: bool

    def url(self, path: str) -> str:
        """``path`` under this address, the one place that joins them. A
        workspace's address that is no base is refused here too, though it is
        when saved: the row may be older than the check."""
        if self.public_only and not is_base(self.base_url):
            raise OutboundRefused("the address holds a query or a fragment")
        return self.base_url.rstrip("/") + path

    def client(self, *, timeout: float) -> httpx.AsyncClient:
        """An HTTP client for this address. A workspace's own is reached over
        https and only on the public internet, resolved once and pinned; the
        operator's is reached as configured, an internal gateway included.
        Neither follows a redirect, which would be an address nobody chose."""
        return httpx.AsyncClient(
            timeout=timeout,
            transport=PublicOnlyTransport() if self.public_only else None,
            trust_env=not self.public_only,
            follow_redirects=False,
        )


@dataclass(frozen=True)
class LLMResult:
    """An answer and what it consumed. The one place that says what each
    count means; an adapter translates its provider's ``usage`` into it.

    The prompt is split in kinds that do not overlap, because each is paid at
    a price of its own: ``tokens_in`` is only what was paid as plain input.
    ``prompt_tokens`` is their sum, for whoever wants the size of the prompt.
    """

    text: str
    tokens_in: int
    #: Everything generated, reasoning included.
    tokens_out: int
    model_id: str
    #: Served from the provider's cache.
    cache_read_tokens: int = 0
    #: Written to the cache for the provider's default lifetime (Anthropic
    #: five minutes, OpenAI thirty).
    cache_write_tokens: int = 0
    #: Written to the cache for one hour (Anthropic only).
    cache_write_1h_tokens: int = 0
    #: The part of ``tokens_out`` spent reasoning; ``None`` when the provider
    #: does not say.
    reasoning_tokens: int | None = None
    #: Whose price list the call is charged on. ``None`` when the endpoint is
    #: not one of the provider's own, so no list says what it cost.
    provider_id: str | None = None
    #: Where the provider says it ran the call, when residency has a price.
    region: str | None = None

    @property
    def prompt_tokens(self) -> int:
        return (
            self.tokens_in
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.cache_write_1h_tokens
        )


@dataclass(frozen=True)
class TranscriptResult:
    text: str
    model_id: str
    audio_seconds: int


@dataclass(frozen=True)
class TtsResult:
    audio_ref: str
    model_id: str
    chars: int


@runtime_checkable
class LLMProvider(Protocol):
    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult: ...


@runtime_checkable
class TranscriptionProvider(Protocol):
    async def transcribe(
        self,
        *,
        audio_ref: str,
        audio_seconds: int,
        audio_bytes: bytes | None = None,
        mime_type: str | None = None,
    ) -> TranscriptResult: ...


@runtime_checkable
class TtsProvider(Protocol):
    async def synthesize(self, *, text: str) -> TtsResult: ...


# --- Reference local implementations (lazy, optional, not CI) ---


class LocalLLM:
    """The absence of a model: what a workspace with no provider resolves to.
    Its ``complete`` always refuses; callers that answer a person check for
    it and say why (the server runs no model of its own since task
    160c6565)."""

    model_id = "local-llm"

    async def complete(  # pragma: no cover - model/network
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        raise RuntimeError("no language model is configured for this workspace")


class LocalSTT:
    """Reference STT backed by ``faster-whisper`` when available.

    The extra is optional: if the package is not importable, the
    provider raises a clear error so the caller (notes.transcribe)
    can degrade gracefully (the audio remains playable; the note's
    ``last_error`` records the missing extra). Model/quantisation
    come from the ``MYCELIUM_STT_MODEL`` / ``MYCELIUM_STT_DEVICE`` env vars
    so a self-host can pick `small` (CPU, ~250 MB) or `large-v3`
    (GPU, ~3 GB) without code changes.
    """

    model_id = "local-whisper"
    _model: object | None = None  # cached across calls

    @classmethod
    def _load_model(cls) -> object:
        if cls._model is not None:
            return cls._model
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - optional extra
            raise RuntimeError(
                "LocalSTT requires the 'faster-whisper' extra (pip install faster-whisper)"
            ) from exc
        import os

        size = os.environ.get("MYCELIUM_STT_MODEL", "small")
        device = os.environ.get("MYCELIUM_STT_DEVICE", "cpu")
        compute_type = os.environ.get("MYCELIUM_STT_COMPUTE_TYPE", "int8")
        cls._model = WhisperModel(size, device=device, compute_type=compute_type)
        return cls._model

    async def transcribe(  # pragma: no cover - model/network
        self,
        *,
        audio_ref: str,
        audio_seconds: int,
        audio_bytes: bytes | None = None,
        mime_type: str | None = None,
    ) -> TranscriptResult:
        if audio_bytes is None:
            raise RuntimeError(
                "LocalSTT needs the raw audio bytes; "
                "the caller must resolve audio_ref before invoking."
            )
        import asyncio
        import tempfile
        from pathlib import Path

        def _ext(mt: str | None) -> str:
            if not mt:
                return ".ogg"
            if "mp4" in mt or "m4a" in mt:
                return ".m4a"
            if "webm" in mt:
                return ".webm"
            if "wav" in mt:
                return ".wav"
            return ".ogg"

        suffix = _ext(mime_type)
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = tmp.name
        try:

            def _run() -> str:
                model = self._load_model()
                # faster-whisper returns a (segments, info) tuple; we
                # join the segment texts (whitespace-separated) for the
                # full transcript. Italian + auto-detect default; an
                # MYCELIUM_STT_LANG env var can pin the language.
                import os

                lang = os.environ.get("MYCELIUM_STT_LANG") or None
                segments, _ = model.transcribe(  # type: ignore[attr-defined]
                    tmp_path,
                    language=lang,
                    vad_filter=True,
                )
                return " ".join(seg.text.strip() for seg in segments).strip()

            text = await asyncio.to_thread(_run)
        finally:
            # Offload the blocking unlink too (same thread-pool pattern as
            # the transcription above) so the event loop is never blocked.
            await asyncio.to_thread(Path(tmp_path).unlink, missing_ok=True)
        return TranscriptResult(
            text=text,
            model_id=self.model_id,
            audio_seconds=audio_seconds,
        )


class LocalTTS:
    model_id = "local-tts"

    async def synthesize(self, *, text: str) -> TtsResult:  # pragma: no cover
        raise RuntimeError("LocalTTS requires the local-tts extra")


_llm_override: Callable[[], LLMProvider] | None = None
_stt_override: Callable[[], TranscriptionProvider] | None = None
_tts_override: Callable[[], TtsProvider] | None = None


def set_llm_override(fn: Callable[[], LLMProvider] | None) -> None:
    global _llm_override
    _llm_override = fn


def set_stt_override(fn: Callable[[], TranscriptionProvider] | None) -> None:
    global _stt_override
    _stt_override = fn


def set_tts_override(fn: Callable[[], TtsProvider] | None) -> None:
    global _tts_override
    _tts_override = fn


def get_llm() -> LLMProvider:
    return _llm_override() if _llm_override is not None else LocalLLM()


def get_stt() -> TranscriptionProvider:
    return _stt_override() if _stt_override is not None else LocalSTT()


def get_tts() -> TtsProvider:
    return _tts_override() if _tts_override is not None else LocalTTS()
