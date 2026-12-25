"""Per-org hosted embedder resolution (task 5276207e).

The hosted tier mirror of :mod:`mycelium_core.services.llm_resolver`. The
LOCAL tier is always-on (``embedder.get_embedder()`` -> bge-m3, the
``embedding`` column); this module resolves the optional HOSTED tier
(``embedding_hosted`` halfvec column) per org:

- no row / inactive / ``local`` / no key resolvable -> ``None`` (the org
  has no hosted tier; writes/reads use the local tier only);
- ``scaleway`` with the org's OWN Fernet key -> ``(HostedEmbedder, byok)``;
- ``scaleway`` on OUR key (``settings.scaleway_api_key``) -> ``(..., our_key)``.

Every hosted embedder MUST emit ``embed_dims.EMBED_DIM_HOSTED``; the
fail-closed probe in ``set_org_embedder_provider`` rejects a key/model
that can't, so a bad config is never stored active.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.crypto import decrypt_secret, encrypt_secret
from mycelium_core.embed_dims import EMBED_DIM_HOSTED
from mycelium_core.embedder import (
    Embedder,
    EmbedSide,
    HostedEmbedder,
    get_hosted_embedder_override,
)
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.billing import CostBasis
from mycelium_core.models.membership import Role
from mycelium_core.models.org_embedder_provider import EmbedderProviderKind, OrgEmbedderProvider
from mycelium_core.services import audit, provider_probe
from mycelium_core.services.provider_endpoint import (
    endpoint,
    require_key_with_address,
    require_public_address,
)
from mycelium_core.services.rbac import require_role

# Default Scaleway embedding model (SHORT id, as ``/v1/models`` lists).
# qwen3-embedding-8b is Matryoshka (native 4096); verified to return
# exactly the fleet hosted dim (4000) with ``dimensions=4000``.
_DEFAULT_SCALEWAY_EMBED_MODEL = "qwen3-embedding-8b"


async def get_org_embedder_provider(
    session: AsyncSession, org_id: uuid.UUID
) -> OrgEmbedderProvider | None:
    return (
        await session.execute(
            select(OrgEmbedderProvider).where(OrgEmbedderProvider.org_id == org_id)
        )
    ).scalar_one_or_none()


def _build_scaleway_embedder(
    *, own_key: str | None, own_address: str | None, model: str | None
) -> HostedEmbedder:
    settings = get_settings()
    return HostedEmbedder(
        endpoint(
            own_key=own_key,
            own_address=own_address,
            platform_key=settings.scaleway_api_key,
            platform_address=settings.scaleway_base_url,
        ),
        model=model or _DEFAULT_SCALEWAY_EMBED_MODEL,
        target_dim=EMBED_DIM_HOSTED,
    )


@dataclass(frozen=True, slots=True)
class EffectiveHostedEmbedder:
    """The hosted embedding tier a workspace's writes and reads reach, and
    who pays for it: the one decision the resolver and the configuration
    read (``services.workspace_configuration``) share. The local tier
    (bge-m3) always runs besides it, at no token cost."""

    provider: str
    model: str
    basis: CostBasis


def effective_hosted_embedder(
    cfg: OrgEmbedderProvider | None, *, own_key: bool
) -> EffectiveHostedEmbedder | None:
    """The hosted tier, or None when the workspace has none (off, local, or
    no key anywhere). ``own_key``: the workspace stored a key of its own."""
    if get_hosted_embedder_override() is not None:
        return EffectiveHostedEmbedder("override", "override", CostBasis.our_key)
    if cfg is None or not cfg.is_active or cfg.provider != EmbedderProviderKind.scaleway:
        return None
    if not own_key and not get_settings().scaleway_api_key:
        return None
    return EffectiveHostedEmbedder(
        cfg.provider,
        cfg.model or _DEFAULT_SCALEWAY_EMBED_MODEL,
        CostBasis.byok if own_key else CostBasis.our_key,
    )


async def resolve_hosted_embedder(
    session: AsyncSession, org_id: uuid.UUID
) -> tuple[Embedder, CostBasis] | None:
    """The org's hosted embedder + the basis to meter it on, or ``None``
    when the org has no hosted tier (writes/reads stay local-only);
    ``effective_hosted_embedder`` decides, this builds the client."""
    override = get_hosted_embedder_override()
    if override is not None:
        return override(), CostBasis.our_key
    cfg = await get_org_embedder_provider(session, org_id)
    own_key = (
        decrypt_secret(cfg.api_key_ciphertext)
        if cfg is not None and cfg.api_key_ciphertext
        else None
    )
    choice = effective_hosted_embedder(cfg, own_key=bool(own_key))
    if choice is None or cfg is None:
        return None
    embedder = _build_scaleway_embedder(
        own_key=own_key, own_address=cfg.base_url, model=choice.model
    )
    return embedder, choice.basis


async def _probe_embedder_key(
    kind: EmbedderProviderKind, *, key: str, model: str | None, base_url: str | None
) -> None:
    """Fail-closed: embed a tiny text with the candidate hosted embedder
    and require it to emit exactly the fleet hosted dim, so a key/model
    that can't fill ``embedding_hosted`` is never stored active. Every
    failure raises; ``provider_probe`` says which."""
    try:
        if kind == EmbedderProviderKind.scaleway:
            embedder = _build_scaleway_embedder(own_key=key, own_address=base_url, model=model)
            res = await embedder.embed("ping", side=EmbedSide.document)
            if len(res.vector) != EMBED_DIM_HOSTED:
                raise DomainError(
                    MessageCode.PROVIDER_MODEL_WRONG_SIZE,
                    model=model or _DEFAULT_SCALEWAY_EMBED_MODEL,
                    size=len(res.vector),
                    expected=EMBED_DIM_HOSTED,
                )
    except DomainError:
        raise
    except Exception as exc:
        raise provider_probe.refusal(exc, model=model or _DEFAULT_SCALEWAY_EMBED_MODEL) from exc


async def set_org_embedder_provider(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    provider: str,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    validate_key: bool = True,
) -> OrgEmbedderProvider:
    """Admin: select the org's hosted embedder. ``api_key`` semantics on
    update: ``None`` leaves the stored key untouched, ``""`` clears it
    (back to our-key/local), a value (re)encrypts and stores it (BYOK).
    ``base_url`` is an address of the workspace's own: with its key, and on
    the public internet (``provider_endpoint``).
    A NEW key is fail-closed probed (must emit the hosted dim) unless
    ``validate_key=False``."""
    await require_role(session, org_id, actor_id, Role.admin)
    try:
        kind = EmbedderProviderKind(provider)
    except ValueError as exc:
        raise DomainError(MessageCode.DOMAIN_ERROR) from exc

    existing = await get_org_embedder_provider(session, org_id)
    require_key_with_address(
        address=base_url,
        api_key=api_key,
        stored_address=existing.base_url if existing else None,
        has_stored_key=bool(existing and existing.api_key_ciphertext),
    )
    await require_public_address(base_url)
    if validate_key and api_key and kind != EmbedderProviderKind.local:
        await _probe_embedder_key(kind, key=api_key, model=model, base_url=base_url)

    if existing is None:
        row = OrgEmbedderProvider(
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
        entity="org_embedder_provider",
        entity_id=None,
        action="set",
        diff={"provider": kind.value, "model": model or "", "base_url": base_url or ""},
    )
    return row
