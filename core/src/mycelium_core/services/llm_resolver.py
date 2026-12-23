"""Per-org LLM provider resolution (task 8afda4e7).

The single place that turns an org's configured provider into a concrete
``LLMProvider`` plus the ``CostBasis`` the metering seam charges on:

- no row / inactive / ``local`` -> ``ai_providers.get_llm()``, basis
  ``local``: the ``LocalLLM`` stub, which refuses every completion, or the
  fake a test installed with ``set_llm_override``. No in-process model
  exists (the in-cluster one was retired, task 160c6565), so a caller that
  must tell a person why nothing answered checks for the stub;
- hosted (``openai`` / ``anthropic``) with the org's OWN Fernet-encrypted
  key -> that provider, basis ``byok``;
- hosted with NO own key -> that provider on OUR key
  (``settings.*_api_key``), basis ``our_key``;
- hosted but no key resolvable at all -> degrade to the local seam, as
  above (resolution never raises; the stub refuses at ``complete``).

The metering wrapper (MeteredLLM, task a66ba043) consumes the
``(provider, basis)`` pair; see ``resolve_llm``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.ai_providers import LLMProvider, LLMResult, get_llm
from mycelium_core.config import get_settings
from mycelium_core.crypto import decrypt_secret, encrypt_secret
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.llm_anthropic import AnthropicLLM
from mycelium_core.llm_openai import OpenAILLM
from mycelium_core.models.billing import CostBasis
from mycelium_core.models.membership import Role
from mycelium_core.models.org_llm_provider import LLMProviderKind, OrgLLMProvider
from mycelium_core.services import audit, billing, provider_probe
from mycelium_core.services.provider_endpoint import endpoint, require_key_with_address
from mycelium_core.services.rbac import require_role

# Safety-net model ids if a hosted provider is configured without a model.
# ``tests/test_fallback_models_are_served.py`` compares them with what the
# providers announced as leaving.
_DEFAULT_OPENAI_MODEL = "gpt-6-luna"
_DEFAULT_ANTHROPIC_MODEL = "claude-haiku-5-5"
# Scaleway serverless default (SHORT id, as ``/v1/models`` lists and the
# inference endpoint accepts; verified against the real API 2026-06-04).
# Only the safety net when an org selects scaleway without naming a model.
_DEFAULT_SCALEWAY_MODEL = "mistral-small-3.2-24b-instruct-2506"


async def get_org_llm_provider(session: AsyncSession, org_id: uuid.UUID) -> OrgLLMProvider | None:
    return (
        await session.execute(select(OrgLLMProvider).where(OrgLLMProvider.org_id == org_id))
    ).scalar_one_or_none()


@dataclass(frozen=True, slots=True)
class EffectiveModel:
    """Which model a workspace's calls actually reach, and who pays for
    them: the one decision both the resolver and the configuration read
    (``services.workspace_configuration``) take, so what an agent is told
    is what a call does. ``configured`` is what the workspace chose;
    ``provider`` is what runs, ``local`` when the choice cannot run (off, or
    no key anywhere)."""

    configured: str
    provider: str
    model: str | None
    basis: CostBasis


_PLATFORM_KEY = {
    LLMProviderKind.openai: "openai_api_key",
    LLMProviderKind.scaleway: "scaleway_api_key",
    LLMProviderKind.anthropic: "anthropic_api_key",
}
_DEFAULT_MODEL = {
    LLMProviderKind.openai: _DEFAULT_OPENAI_MODEL,
    LLMProviderKind.scaleway: _DEFAULT_SCALEWAY_MODEL,
    LLMProviderKind.anthropic: _DEFAULT_ANTHROPIC_MODEL,
}


def effective_llm(cfg: OrgLLMProvider | None, *, own_key: bool) -> EffectiveModel:
    """The model the workspace's calls reach. ``own_key``: the workspace
    stored a key of its own (BYOK)."""
    configured = cfg.provider if cfg is not None else LLMProviderKind.local.value
    local = EffectiveModel(configured, LLMProviderKind.local.value, None, CostBasis.local)
    if cfg is None or not cfg.is_active or cfg.provider == LLMProviderKind.local:
        return local
    try:
        kind = LLMProviderKind(cfg.provider)
    except ValueError:  # an unknown provider string slipped past the CHECK
        return local
    if not own_key and not getattr(get_settings(), _PLATFORM_KEY[kind]):
        return local
    return EffectiveModel(
        configured,
        kind.value,
        cfg.model or _DEFAULT_MODEL[kind],
        CostBasis.byok if own_key else CostBasis.our_key,
    )


async def resolve_provider(
    session: AsyncSession, org_id: uuid.UUID
) -> tuple[LLMProvider, CostBasis]:
    """Resolve the org's provider and the basis to meter it on
    (``effective_llm`` decides; this builds the client)."""
    cfg = await get_org_llm_provider(session, org_id)
    own_key = (
        decrypt_secret(cfg.api_key_ciphertext)
        if cfg is not None and cfg.api_key_ciphertext
        else None
    )
    choice = effective_llm(cfg, own_key=bool(own_key))
    if choice.basis == CostBasis.local or cfg is None:
        return get_llm(), CostBasis.local
    settings = get_settings()
    kind = LLMProviderKind(choice.provider)
    platform_key = getattr(settings, _PLATFORM_KEY[kind])
    model = cast(str, choice.model)
    # Which provider the platform's key belongs to is said by the setting it is
    # stored in, whatever gateway the operator reaches it through; a call on it
    # is charged on that provider's list. On the workspace's own key the
    # address decides, because nobody here knows what is behind it.
    priced_as = None if own_key else kind.value
    provider: LLMProvider
    if kind == LLMProviderKind.anthropic:
        provider = AnthropicLLM(
            api_key=own_key or platform_key,
            model=model,
            base_url=settings.anthropic_base_url,
            version=settings.anthropic_version,
            provider_id=priced_as,
        )
    else:
        # Scaleway Generative APIs are OpenAI-compatible: OpenAILLM with a
        # Scaleway base_url.
        default_url = (
            settings.scaleway_base_url
            if kind == LLMProviderKind.scaleway
            else settings.openai_base_url
        )
        at = endpoint(
            own_key=own_key,
            own_address=cfg.base_url,
            platform_key=platform_key,
            platform_address=default_url,
        )
        provider = OpenAILLM(
            api_key=at.key, model=model, base_url=at.base_url, provider_id=priced_as
        )
    return provider, choice.basis


class MeteredLLM:
    """``LLMProvider`` decorator that meters every ``complete()`` AT THE
    SEAM (task a66ba043), so no call site can forget to charge. After the
    wrapped call it records usage via ``billing.meter_if_billable`` with
    the real token counts from ``LLMResult`` and the per-org ``basis``: a
    call on a hosted key always leaves a row, with an unknown cost where
    nobody knows the price; a local one without a rate card is free and leaves
    none. ``our_key`` charges the provider's cost x markup, or our own price,
    and ``byok`` the byok factor. Idempotent
    by ``operation_id`` (re-running the same op never double-charges)."""

    def __init__(
        self,
        inner: LLMProvider,
        *,
        session: AsyncSession,
        org_id: uuid.UUID,
        actor_id: uuid.UUID,
        operation_id: str,
        basis: CostBasis,
        op: str = "llm",
    ) -> None:
        self._inner = inner
        self._session = session
        self._org_id = org_id
        self._actor_id = actor_id
        self._operation_id = operation_id
        self._basis = basis
        self._op = op
        # Credits recorded against this wrapper's operation: a caller with a
        # budget of its own (the Telegram assistant's per-turn cap) reads the
        # spend from the seam that charged it rather than metering a second
        # time. Assigned, not added: the operation is idempotent, so a replay
        # returns the same record and must not count twice.
        self.charged = Decimal(0)

    @property
    def model_id(self) -> str | None:
        return getattr(self._inner, "model_id", None)

    async def ensure_affordable(self, *, tokens_in: int, tokens_out: int) -> None:
        """Refuse before the provider is called when the wallet could not pay
        an estimated ``tokens_in`` / ``tokens_out`` (see
        :func:`billing.ensure_affordable`). For unattended callers; a call a
        person waits on can keep relying on the debit after the answer."""
        await billing.ensure_affordable(
            self._session,
            org_id=self._org_id,
            call=LLMResult(
                text="",
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                model_id=self.model_id or "",
                provider_id=getattr(self._inner, "provider_id", None),
            ),
            basis=self._basis,
        )

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        # Meter AFTER the provider answers, on the real token counts. A
        # provider failure raises before any charge (sweeps then no-op).
        result = await self._inner.complete(system=system, messages=messages)
        rec = await billing.meter_if_billable(
            self._session,
            org_id=self._org_id,
            actor_id=self._actor_id,
            operation_id=self._operation_id,
            op=self._op,
            call=result,
            basis=self._basis,
        )
        if rec is not None:
            self.charged = rec.credits
        return result


async def resolve_llm(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    operation_id: str,
    op: str = "llm",
) -> LLMProvider:
    """The metered seam: the org's resolved provider wrapped in
    :class:`MeteredLLM`. Callers (narration T3, worker sweeps) use this
    instead of a bare ``get_llm()`` so metering is an invariant, not a
    per-call-site choice."""
    provider, basis = await resolve_provider(session, org_id)
    return MeteredLLM(
        provider,
        session=session,
        org_id=org_id,
        actor_id=actor_id,
        operation_id=operation_id,
        basis=basis,
        op=op,
    )


async def _probe_provider_key(
    kind: LLMProviderKind, *, key: str, model: str | None, base_url: str | None
) -> None:
    """Fail-closed key validation: build the candidate hosted provider and
    issue a minimal (1-token) completion so a non-working key/model is
    never persisted as active. Every failure raises; ``provider_probe`` says
    whether it was the key, the model or neither. ``local`` is never probed.
    """
    settings = get_settings()
    model = model or _DEFAULT_MODEL[kind]
    try:
        if kind == LLMProviderKind.anthropic:
            probe: LLMProvider = AnthropicLLM(
                api_key=key,
                model=model,
                base_url=settings.anthropic_base_url,
                version=settings.anthropic_version,
                max_tokens=1,
            )
        elif kind == LLMProviderKind.scaleway:
            probe = OpenAILLM(
                api_key=key,
                model=model,
                base_url=base_url or settings.scaleway_base_url,
                max_tokens=1,
            )
        else:  # openai (OpenAI-compatible)
            probe = OpenAILLM(
                api_key=key,
                model=model,
                base_url=base_url or settings.openai_base_url,
                # Its models reason inside this limit, so one token leaves no
                # room for an answer. A ceiling, not what the probe spends.
                max_tokens=512,
            )
        await probe.complete(system=None, messages=[("user", "ping")])
    except Exception as exc:
        raise provider_probe.refusal(exc, model=model) from exc


async def set_org_llm_provider(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    provider: str,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    validate_key: bool = True,
) -> OrgLLMProvider:
    """Admin: select the org's provider. ``api_key`` semantics on update:
    ``None`` leaves the stored key untouched, ``""`` clears it (back to
    our-key/local), a value (re)encrypts and stores it (BYOK). ``base_url``
    is an address of the workspace's own and comes with its key
    (``provider_endpoint``); NULL is the provider's.

    ``validate_key``: when a NEW ``api_key`` is supplied for a hosted
    provider, fail-closed probe it (1-token call) before persisting, so a
    bad BYOK key is never stored active. Tests/programmatic callers that
    don't want a network round-trip pass ``validate_key=False``.
    """
    await require_role(session, org_id, actor_id, Role.admin)
    try:
        kind = LLMProviderKind(provider)
    except ValueError as exc:
        raise DomainError(MessageCode.DOMAIN_ERROR) from exc

    existing = await get_org_llm_provider(session, org_id)
    require_key_with_address(
        address=base_url,
        api_key=api_key,
        stored_address=existing.base_url if existing else None,
        has_stored_key=bool(existing and existing.api_key_ciphertext),
    )
    keeps_key = api_key is None and existing is not None and existing.api_key_ciphertext
    if kind != LLMProviderKind.local and not api_key and not keeps_key:
        chosen = model or _DEFAULT_MODEL[kind]
        if not await billing.has_price(session, provider=kind.value, model_id=chosen):
            raise DomainError(MessageCode.PROVIDER_MODEL_NOT_PRICED, model=chosen)
    if validate_key and api_key and kind != LLMProviderKind.local:
        await _probe_provider_key(kind, key=api_key, model=model, base_url=base_url)

    if existing is None:
        row = OrgLLMProvider(
            org_id=org_id,
            provider=kind.value,
            model=model,
            base_url=base_url,
            api_key_ciphertext=encrypt_secret(api_key) if api_key else None,
        )
        session.add(row)
        await session.flush()
    else:
        existing.provider = kind.value
        existing.model = model
        existing.base_url = base_url
        if api_key is not None:
            existing.api_key_ciphertext = encrypt_secret(api_key) if api_key else None
        existing.version += 1
        await session.flush()
        row = existing
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="org_llm_provider",
        entity_id=None,
        action="set",
        diff={"provider": kind.value, "model": model or "", "base_url": base_url or ""},
    )
    return row
