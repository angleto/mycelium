"""How a workspace's model work is configured, read without a secret (task 968ae858).

An agent deciding whether an act spends model tokens (rewriting two thousand
note bodies, say) has to know three things: which LLM the workspace's calls
reach and who pays for it, whether a hosted embedder runs beside the local
one, and which work the server starts on its own when a body changes. Before
this module the first two were readable only by a person (``GET
/llm-provider``, ``GET /embedder-provider``) and the third only from the
deployment's configuration, so an agent answered from a guess.

The provider decisions are not re-derived here: ``effective_llm`` and
``effective_hosted_embedder`` are the ones the resolvers build their clients
from, so what this read says is what a call does.

What this read never carries: a key, its ciphertext, or a base URL (a URL
can carry a credential, and the agent's question does not need it).

The server flags are this process's settings. In the deployments this
project ships, the API and the worker read the same configuration, so they
are the worker's too; a deployment that gives the worker its own
environment makes this read describe the API's.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import Settings, get_settings
from mycelium_core.models.billing import CostBasis
from mycelium_core.services import embedder_resolver, llm_resolver


class ModelUse(enum.StrEnum):
    """What a piece of autonomous work spends."""

    llm = "llm"
    embedder = "embedder"


@dataclass(frozen=True, slots=True)
class AutonomousModelWork:
    """Work the server starts without a caller and that calls a model.

    ``on`` is the gate the worker itself evaluates, declared once here
    (the worker imports it), so this read and the worker cannot disagree."""

    job: str
    uses: ModelUse
    wakes_on: str
    on: Callable[[Settings], bool]


KG_EXTRACTION = AutonomousModelWork(
    job="kg_extraction",
    uses=ModelUse.llm,
    wakes_on="a note whose body changed since its last extraction",
    on=lambda s: s.garden_loop_enabled and s.kg_autonomous_extract_enabled,
)
REVISION_SUMMARY = AutonomousModelWork(
    job="revision_summary",
    uses=ModelUse.llm,
    wakes_on="a revision recorded without a summary",
    on=lambda _s: True,
)
SEARCH_EMBEDDING = AutonomousModelWork(
    job="search_embedding",
    uses=ModelUse.embedder,
    wakes_on="a note, task or memory whose text has no embedding for its current body",
    on=lambda _s: True,
)

EMAIL_DRAFTING = AutonomousModelWork(
    job="email_drafting",
    uses=ModelUse.llm,
    wakes_on="an email queued for a drafted reply (never sent without a person)",
    on=lambda s: s.email_responder_enabled,
)

#: Every piece of autonomous work that calls a model. A worker job that
#: resolves a model and is missing here fails
#: ``test_workspace_configuration``.
AUTONOMOUS_MODEL_WORK: tuple[AutonomousModelWork, ...] = (
    KG_EXTRACTION,
    REVISION_SUMMARY,
    SEARCH_EMBEDDING,
    EMAIL_DRAFTING,
)


@dataclass(frozen=True, slots=True)
class LLMConfiguration:
    configured: str
    provider: str
    model: str | None
    basis: CostBasis
    is_active: bool
    has_own_key: bool


@dataclass(frozen=True, slots=True)
class EmbedderConfiguration:
    local_model: str
    hosted_provider: str | None
    hosted_model: str | None
    hosted_basis: CostBasis | None
    configured: str
    is_active: bool
    has_own_key: bool


@dataclass(frozen=True, slots=True)
class AutonomousWorkState:
    job: str
    uses: ModelUse
    wakes_on: str
    on: bool
    #: Whether a run of it is billed in tokens: on, and the model it uses
    #: is not local.
    spends_tokens: bool


@dataclass(frozen=True, slots=True)
class WorkspaceConfiguration:
    llm: LLMConfiguration
    embedder: EmbedderConfiguration
    autonomous: tuple[AutonomousWorkState, ...]


async def read(session: AsyncSession, org_id: uuid.UUID) -> WorkspaceConfiguration:
    settings = get_settings()
    llm_row = await llm_resolver.get_org_llm_provider(session, org_id)
    llm_own = bool(llm_row is not None and llm_row.api_key_ciphertext)
    llm = llm_resolver.effective_llm(llm_row, own_key=llm_own)
    emb_row = await embedder_resolver.get_org_embedder_provider(session, org_id)
    emb_own = bool(emb_row is not None and emb_row.api_key_ciphertext)
    hosted = embedder_resolver.effective_hosted_embedder(emb_row, own_key=emb_own)

    llm_billed = llm.basis != CostBasis.local
    embedder_billed = hosted is not None
    autonomous = tuple(
        AutonomousWorkState(
            job=w.job,
            uses=w.uses,
            wakes_on=w.wakes_on,
            on=w.on(settings),
            spends_tokens=w.on(settings)
            and (llm_billed if w.uses == ModelUse.llm else embedder_billed),
        )
        for w in AUTONOMOUS_MODEL_WORK
    )
    return WorkspaceConfiguration(
        llm=LLMConfiguration(
            configured=llm.configured,
            provider=llm.provider,
            model=llm.model
            if llm_billed
            else (settings.open_model if settings.ollama_url else None),
            basis=llm.basis,
            is_active=llm_row.is_active if llm_row is not None else True,
            has_own_key=llm_own,
        ),
        embedder=EmbedderConfiguration(
            local_model=settings.embed_model,
            hosted_provider=hosted.provider if hosted else None,
            hosted_model=hosted.model if hosted else None,
            hosted_basis=hosted.basis if hosted else None,
            configured=emb_row.provider if emb_row is not None else "local",
            is_active=emb_row.is_active if emb_row is not None else True,
            has_own_key=emb_own,
        ),
        autonomous=autonomous,
    )
