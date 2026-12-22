"""Hierarchical memory service (docs/adr/0005, 0016, 0101, FR-8).

The workspace is the reading boundary: every query carries ``org_id`` on
top of RLS + partitioning, never relevance (ADR-0101). A project is a
filter a search may name, not a boundary (``_project_pred``, ADR-0123). Retrieval is
deterministic hybrid RRF (semantic cosine + lexical tsvector),
oversampled per branch, fused with k=60 and a stable tiebreak. Writing
an embedding is a metered cost operation (ADR-0019). The cold tier is
always queryable; the tier is a latency hint, never retention. GDPR
erasure cascades by provenance. Consolidation never merges
across workspaces or projects (``consolidate`` refuses it).
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ColumnElement,
    and_,
    any_,
    cast,
    delete,
    func,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.embed_dims import EMBED_DIM, EMBED_DIM_HOSTED
from mycelium_core.embedder import (
    Embedder,
    EmbedResult,
    EmbedSide,
    estimate_tokens,
    get_embedder,
)
from mycelium_core.errors import ConflictError, DomainError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.billing import CostBasis
from mycelium_core.models.comment_index_pointer import CommentIndexPointer
from mycelium_core.models.email import EmailMessage
from mycelium_core.models.identity import Identity, IdentityKind
from mycelium_core.models.membership import Role
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob, MemoryBlobTag, Reach
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.services import audit, billing, idempotency, note_lineage, taxonomy
from mycelium_core.services.blob_locks import lock_blobs_for_tagging
from mycelium_core.services.chunker import Chunker
from mycelium_core.services.rbac import require_role
from mycelium_core.services.retrieval.stages.rerank import RerankOutcome

# The perimeter type lives in the retrieval layer, which is where it is
# carried (``RetrievalContext.project_id``) and where the predicate that
# reads it is built. Re-exported here because this module is the address
# every caller already knows it by, and because a caller naming a
# perimeter is asking this service a question, not the pipeline.
from mycelium_core.services.retrieval.types import (
    ANY_PROJECT as ANY_PROJECT,
)
from mycelium_core.services.retrieval.types import (
    ProjectScope,
    _AnyProject,
)

logger = logging.getLogger(__name__)

_RRF_K = 60
_OVERSAMPLE = 50
# Tiered fusion weights. The signals are ranked by precision: an EXACT
# term match (``simple`` FTS) is the strongest; a STEM-only match
# (``italian`` FTS) is fuzzy and over-matches proper nouns ('marzia' vs
# 'marzo'); a SEMANTIC neighbour is the weakest (bge-m3 packs unrelated
# same-language text into a high cosine band). Weighting them apart makes
# an exact hit always outrank a stem-only or semantic-only one under the
# otherwise rank-only RRF, so a keyword/name query is not flooded by
# fuzzy noise. A blob that matches several tiers sums their weights.
_LEXICAL_EXACT_WEIGHT = 1.0
_LEXICAL_STEM_WEIGHT = 0.2
_SEMANTIC_RRF_WEIGHT = 0.2
# Relative-score floor: after fusion, drop candidates below this fraction
# of the top score. A keyword query has a wide gap (lexical hits high,
# weighted-down semantic noise far below) so the noise is cut; a
# conceptual query has a flat all-semantic profile so nothing is cut
# (recall preserved). See RelativeFloorStage.
_RELATIVE_FLOOR_RATIO = 0.4
# Humus read-path (ADR-0034, task 06fbf2a7). Archived material that the
# decomposition pipeline flagged (``notes.humus_flag``) re-enters the
# focused walk as a PARALLEL source, late-fused with a SMALL boost and
# hard-capped so it cannot crowd out live notes.
#   * ``_HUMUS_RRF_BOOST`` (0.2): the branch weight (ADR: "a small
#     boost"). On the same precision tier as the semantic/stem signals,
#     NOT the exact tier (1.0): a humus atom gets a nudge above an
#     equivalent live note, but never overrides an exact lexical match,
#     and the fused scale stays low enough that the relative-floor
#     pruning of live results is unaffected. (The ADR's illustrative
#     "k=10 in RRF" assumed a standalone two-list fusion; this pipeline
#     fuses every branch at one k=_RRF_K, so the boost is the weight.)
#   * ``_HUMUS_FOCUSED_CAP`` (0.3): hard cap = 30% of the focused slots.
_HUMUS_RRF_BOOST = 0.2
_HUMUS_FOCUSED_CAP = 0.3
# Fase 4 (task 561c6aca): the graph-proximity source is fused as an extra RRF
# branch weighted like humus (a nudge on the low-precision tier, never an
# override of an exact lexical match), at the same ``_RRF_K``. Dark by default
# (``settings.graph_stage_enabled``).
_GRAPH_RRF_WEIGHT = 0.2

# Provenance-erase statement chunk (task c5da112c). Each (kind, id) pair
# compiles to 2 binds on asyncpg (hard cap 32767 args): 5000 pairs keeps
# a single statement an order of magnitude below the cap, so a large
# empty-trash / retention batch can never wedge on parameter count.
_ERASE_CHUNK = 5000
# Per-org key (Organization.settings JSONB) for the semantic-similarity
# floor applied in SemanticDenseStage. 0.0 = disabled (historical
# behaviour). Tuned live from the admin GUI; see services.retrieval.
SEMANTIC_MIN_SIM_KEY = "retrieval_semantic_min_similarity"
# Per-org key for the grader/abstain floor applied in GraderMinStage to
# the fused RRF score (WS-B1). When the top hit's fused score falls below
# it the search abstains ([]) instead of returning the first weak hit --
# "decide what to ignore like a person". 0.0 = disabled (historical
# behaviour). Sequenced after WS-A: a floor on pure-lexical scores would
# suppress real hits, so it only earns its keep once the dense tier is
# populated. Tuned live from the admin GUI like the semantic floor.
GRADER_MIN_RRF_KEY = "retrieval_grader_min_rrf"
# The grader floor is compared against the FUSED RRF score, whose achievable
# magnitude is tiny: with k=60 and the default weights (exact 1.0 + four 0.2
# branches) the best possible fused score is ~1.8/61 ~= 0.03. A [0,1] domain
# (correct for the cosine semantic floor) is a footgun here -- e.g. 0.5 would
# make EVERY query abstain. Clamp the grader floor to its real domain instead.
GRADER_MIN_RRF_MAX = 0.05


async def _org_setting_float(
    session: AsyncSession, org_id: uuid.UUID, key: str, *, hi: float = 1.0
) -> float | None:
    """Read a numeric per-org setting from the workspace settings bag,
    clamped to [0, ``hi``]. Returns None when absent / malformed / <= 0 (the
    gate-off sentinel shared by the retrieval floors)."""
    from mycelium_core.models.organization import Organization

    raw = (
        await session.execute(select(Organization.settings).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if not isinstance(raw, dict):
        return None
    try:
        val = float(raw.get(key, 0.0))
    except (TypeError, ValueError):
        return None
    val = max(0.0, min(hi, val))
    return val if val > 0.0 else None


async def semantic_min_similarity(session: AsyncSession, org_id: uuid.UUID) -> float:
    """Read the per-org semantic-similarity floor from the workspace
    settings bag, clamped to [0, 1]. Absent / malformed -> 0.0 (gate
    off)."""
    return await _org_setting_float(session, org_id, SEMANTIC_MIN_SIM_KEY) or 0.0


async def grader_min_rrf_floor(session: AsyncSession, org_id: uuid.UUID) -> float | None:
    """Read the per-org grader/abstain floor (on the fused RRF score) from
    the workspace settings bag, clamped to [0, ``GRADER_MIN_RRF_MAX``] (the
    metric's real domain; see the constant). Absent / malformed / <= 0 -> None
    (no abstain, historical behaviour)."""
    return await _org_setting_float(session, org_id, GRADER_MIN_RRF_KEY, hi=GRADER_MIN_RRF_MAX)


# Per-org key for the QUALITY grader/abstain floor keyed off the reranker's
# own relevance score (task f0d24fdb / N3). The RRF grader floor above is
# rank-based and was MEASURED useless for honest abstention (note 3276b266
# §5): a floor on the fused score is a step function -- it encodes only
# cross-branch consensus, not relevance, so no value separates "answerable"
# from "not in memory". The cross-encoder scores query-doc RELEVANCE, which
# is why the honest abstain was keyed off it instead -- and, measured, that
# is not the same question as "is there an answer here" (see below).
#
# STORED AND COMPARED IN THE SEAM'S OWN SCALE, [0, 1] (``RerankResult``), with
# no transform on the way in. The key used to say ``_logit`` and the stage used
# to squash what it read: the provider had already applied the checkpoint's
# sigmoid, so that was a second one, and it left the floor with a usable band of
# [0.5, 0.731]. Renaming the key is free because no surface ever wrote it (the
# workspace settings endpoint exposes only ``retrieval_grader_min_rrf``), so no
# stored value can exist, and any that did would have been calibrated against
# the broken scale. 0 / absent = off.
#
# MEASURED WORTH, 2026-09-13 (docs/eval/reranker-quality-2026-09.md): none that
# survives a test. Over both candidate rerankers, counting "answered correctly
# or honestly silent" across 301 LoCoMo questions, the best floor either one
# reaches is +5 questions at McNemar p=0.18; the top score tells "there is an
# answer here" from "there is not" with AUC 0.598-0.639 against 0.5 for a coin.
# The gate stays off and unexposed rather than shipping a knob with no good
# value.
GRADER_MIN_RERANK_SCORE_KEY = "retrieval_grader_min_rerank_score"


async def grader_min_rerank_score_floor(session: AsyncSession, org_id: uuid.UUID) -> float | None:
    """Read the per-org reranker quality floor, in the seam's [0, 1] scale
    (see GRADER_MIN_RERANK_SCORE_KEY). Absent / malformed / <= 0 -> None (no
    abstain). Only bites when the reranker actually ran (see GraderMinStage):
    the score exists only then."""
    return await _org_setting_float(session, org_id, GRADER_MIN_RERANK_SCORE_KEY)


def embedding_covers_head_only(text: str | None, *, window: int) -> bool:
    """Was this row's vector produced from the HEAD of its text?

    The local embedder's sequence window is capped at
    ``embedder_max_seq_tokens`` (2048, after the 2026-07-24 worker OOM);
    anything longer is truncated by the encoder, so the vector represents
    the beginning of the document and the rest of it is semantically
    invisible while the row reads as fully indexed. Task 11154e32 removed
    this for notes by chunking them, and only for notes: ``pick_chunker``
    returns ``WholeChunker`` for every other namespace, and ``task_search``
    does not call it at all, so a long task description or a long agent
    memory is still one vector at any length. This is the declaration of
    what is left.

    WHAT THE NUMBER IS WORTH. The comparison uses ``estimate_tokens``, the
    chars/4 heuristic the embedder's own batching already trusts with
    memory safety, because nothing in the system holds the real count: the
    local embedder reports ``tokens`` as a WORD count, so even the writer
    does not know. The estimate runs about 10-30% off in either direction,
    so near the window it can be wrong, and it is wrong in the direction of
    over-declaring (chars/4 reads above the true count on ordinary prose).
    Declaring a risk that was not taken costs a caller a read it did not
    need; hiding one costs it the answer.

    WHAT IT DOES NOT COVER: the HOSTED tier. The cap is applied to the
    local model at load (``LocalEmbedder._model_ready``); a hosted provider
    truncates at its own window, which this process does not know and
    therefore does not claim.
    """
    if not text or window <= 0:
        return False
    return estimate_tokens(text, window=window) >= window


# Sentinel model id recorded on a blob written while the embedder is
# unavailable (missing optional extra / load failure): the row is kept
# valid and FTS-searchable, just without a semantic vector. The SPA
# uses this to show "keyword-only" provenance (see /memory/status).
_NO_EMBED_MODEL = "none"


@dataclass(frozen=True)
class Hit:
    blob: MemoryBlob
    rrf: float
    # Winning chunk index when the source is multi-chunk (paragraph-split
    # via ParagraphChunker); 0 for whole-doc / single-vector blobs. The
    # SPA uses this to scroll to the matching paragraph of a long note.
    chunk_index: int = 0
    # ts_headline snippet over the chunk text, populated only when the
    # source is multi-chunk (whole-doc blobs already have a usable
    # preview from blob.summary / blob.text head). ``None`` means
    # "no targeted snippet, fall back to whatever the caller renders".
    chunk_snippet: str | None = None
    # Provenance marker (ADR-0034): "humus" when the hit was surfaced via
    # the parallel humus source (archived material), else None. Drives
    # the leaf icon + the "from archived material" footer in the SPA.
    provenance: str | None = None
    # Per-stage scores carried from the winning Candidate (lexical_exact /
    # lexical_stem / semantic / semantic_hosted / humus / rrf / rerank): lets
    # an MCP caller SEE why a hit ranked where it did, not just the final
    # score. Empty dict for callers that don't surface it.
    scores_by_stage: dict[str, float] = field(default_factory=dict)


# Sentinel model_id for a blob stored keyword-only (embed unavailable/failed):
# FTS covers it but it carries no dense vector. Mirrors task_search.
_KEYWORD_ONLY_MODEL = "none"


@dataclass(frozen=True)
class RetrievalMeta:
    """Why a retrieval returned what it did -- so a caller can tell a
    genuinely-empty result from silently-degraded recall (task 4f3c2207).
    The byte-identical empty response hid three caller-invisible collapses:
    an un-embeddable query, a per-org floor that rejected every neighbour
    (that mis-calibration shipped to prod once), and keyword-only blobs.

    - ``query_embedded``: the query produced an embedding (a dense tier
      ran). False => keyword-only by construction.
    - ``dense_branch_contributed``: the dense branch added >=1 candidate.
    - ``dense_rejected_by_floor``: kNN neighbours dropped by the per-org
      similarity floor (high + not contributed => floor mis-calibrated).
    - ``keyword_only_hits``: returned hits backed by a keyword-only blob.
    - ``abstained``: a grader/abstain floor dropped an otherwise-present top
      hit, so an EMPTY result means "no answer above the quality bar", not
      "nothing indexed". ``abstain_reason`` names the gate that fired (None
      otherwise): ``grader_min_rerank_score`` (the quality floor on the
      cross-encoder's own [0,1] relevance score, task f0d24fdb) or
      ``grader_min_rrf`` (the coarse RRF floor, WS-B1).
    - ``graph_ran`` / ``graph_contributed``: the Fase 4 graph-proximity source
      ran, and how many candidates it added that no live branch had found.
    - ``rerank``: what a rerank did, ``None`` when none was in the pipeline.
      ``ran`` is the only value under which the order is the cross-encoder's;
      every other value (``skipped_gate``, ``skipped_budget``,
      ``unavailable``, ``failed``) means the results are in RRF order, and
      says why. It replaced a ``rerank_failed`` flag that covered only the
      last of those, so a request made where the reranker is off came back
      in RRF order looking exactly like a reranked one.
    - ``embedding_truncated_hits``: returned hits whose vector was produced
      from the HEAD of their text, because the text was longer than the local
      embedder's sequence window. See :func:`embedding_covers_head_only` for
      what the number is worth and what it does not cover.
    """

    query_embedded: bool
    dense_branch_contributed: bool
    dense_rejected_by_floor: int
    keyword_only_hits: int
    abstained: bool = False
    abstain_reason: str | None = None
    rerank: RerankOutcome | None = None
    # Fase 4 graph-proximity source (task 561c6aca): whether the gated graph
    # stage ran, and how many NEW candidates it injected (notes no live branch
    # found). Both zero/false when the stage is off (the default), so an A/B
    # report can attribute a recall delta to the source.
    graph_ran: bool = False
    graph_contributed: int = 0
    # Task ef3f477b (C8). Disjoint from ``keyword_only_hits`` by
    # construction: that one counts hits with NO vector, this one hits whose
    # vector covers only part of the text. Neither can absorb the other.
    embedding_truncated_hits: int = 0


async def _safe_embed(emb: Embedder, text: str, *, side: EmbedSide) -> EmbedResult | None:
    """Embed defensively. The local model depends on an optional extra
    (``sentence-transformers``); if it is missing or fails to load,
    ``embed`` raises (ImportError/RuntimeError/...). Memory must still
    work in keyword-only mode, so any failure (or an empty vector) is
    swallowed here and the caller degrades to FTS-only. Never raises
    because the embedder is unavailable.

    This helper serves both halves of the system -- the write that stores a
    blob and the search that looks for one -- so ``side`` is the caller's to
    state and cannot be defaulted here: defaulting it would silently make
    one of the two wrong for every instruction-tuned model."""
    try:
        result = await emb.embed(text, side=side)
    except Exception:
        # Optional dependency / model load is best-effort: any failure
        # degrades to keyword-only, never propagates to the caller. It is
        # LOGGED because the degradation is otherwise invisible from the
        # outside -- a workspace whose model is misconfigured (a refused
        # width, a checkpoint that will not load) writes blobs with no
        # vector and searches keyword-only, and every one of those looks
        # like an ordinary result. The blob id is not known yet; the
        # request's correlation id carries the attribution.
        logger.warning("embed failed; this write degrades to keyword-only", exc_info=True)
        return None
    if not result.vector:
        return None
    return result


async def _resolve_channel_tag_id(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    channel_tag_id: uuid.UUID | None,
    channel_key: str | None = None,
) -> uuid.UUID | None:
    """Resolve the optional memory channel for a write/search.

    Two ways to address a channel, both RLS-scoped to the tenant:

    - ``channel_tag_id``: an explicit tag id. It must be a tag visible
      in this tenant (RLS scopes ``tags`` to the org) AND of kind
      ``memory_channel`` (NotFound when absent, TAG_KIND_MISMATCH when
      the wrong kind -- behaviour preserved for existing callers).
    - ``channel_key``: the DETERMINISTIC stable slug an integration
      writes into. Resolved to the tenant's *enabled* ``memory_channel``
      tag with that ``system_key`` (CHANNEL_NOT_FOUND if absent or
      disabled, or it belongs to another org -- RLS makes it invisible).

    If BOTH are given they must resolve to the SAME tag, else a domain
    error (an integration must not be ambiguous about its target).
    Manual writes stay channel-OPTIONAL: both None -> None (no forced
    default)."""
    by_key: uuid.UUID | None = None
    if channel_key is not None:
        key_tag = await taxonomy.resolve_channel_by_key(
            session, org_id=org_id, channel_key=channel_key
        )
        by_key = key_tag.id
    if channel_tag_id is None:
        return by_key
    tag = (await session.execute(select(Tag).where(Tag.id == channel_tag_id))).scalar_one_or_none()
    if tag is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    if tag.kind is not TagKind.memory_channel:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    if by_key is not None and by_key != tag.id:
        # An explicit id and a key that point at different channels: the
        # caller is ambiguous about its target, refuse rather than guess
        # (docs/adr/0021: confirm, never guess).
        raise DomainError(MessageCode.DOMAIN_ERROR)
    return tag.id


def _project_pred(project_id: ProjectScope) -> ColumnElement[bool]:
    """Which blobs a retrieval perimeter admits (ADR-0114).

    A named project admits its MEMBERS: the blobs whose scalar names it, and
    the blobs that carry its tag. Task blobs live at the NULL perimeter on
    purpose so that they stay org-wide (ADR-0056), and so do email blobs and
    any blob written with the project only as a tag; with the scalar alone, a
    search filtered on the engineering-handbook project returned none of its
    tasks even for a task's exact title (measured in production on
    2026-12-08, note 6f8309d1). A project tag id IS the project id, so the
    tag clause needs no join on ``tags``.

    The tag clause carries no ``project_id IS NULL`` guard because the
    database makes it redundant: a project tag on a blob with a scalar names
    that same project (migration 0081, constraint triggers), so "carries
    tag X" already implies "scalar is NULL or X". Without the guard the
    tagged members are an array read once from the tag index, and the
    planner ORs it with the scalar index into one bitmap. Measured on
    2026-12-09 with 20 000 blobs in one workspace (8 000 with a scalar,
    8 000 with a tag only, 4 000 with neither; the verification scripts in
    ``tests/verify_ba568e20_perf``), exact lexical branch, the project
    with scalar members, in one run: 4.5 ms with the scalar-only
    predicate, 65-80 ms with the correlated ``EXISTS`` under
    ``project_id IS NULL``, 4.5 ms with this one (the project with tag
    members: 12 ms). The correlated form bitmap-scanned the whole NULL
    perimeter and filtered it; the guard kept with the array form still
    cost 33 ms. Every branch is in ADR-0114, Consequences. What this does
    not cover: the array holds every tagged member of the project, so the
    cost of the tag clause grows with the project's tagged blobs (tasks
    and email of that project), not with the workspace.

    ``None`` keeps its meaning, the NULL perimeter, tagged or not: narrowing
    it to untagged blobs would take every task out of the org-wide search the
    task branch of the unified search relies on.

    A named project also admits every blob whose reach is ``workspace``,
    from whatever project it comes from (docs/adr/0123): a lesson written in
    one project is recalled from a project that did not exist when it was
    written, and the hit still names its origin. The NULL perimeter does not
    take them: it is the explicit "written in no project" filter, and a
    lesson with an origin is not that. The third arm reads the partial index
    ``ix_memory_blobs_reach_workspace``; its cost is in ADR-0123.
    """
    if isinstance(project_id, _AnyProject):
        # No perimeter clause at all. Org scoping is applied by the caller and
        # is what bounds the search; a project is a retrieval perimeter and
        # never an access boundary, so widening it here cannot surface a blob
        # the caller could not already read by id.
        return true()
    if project_id is None:
        return MemoryBlob.project_id.is_(None)
    # ``= ANY(CAST((SELECT array_agg(...)) AS uuid[]))``: the cast makes the
    # subquery an array expression (an InitPlan evaluated once) rather than
    # the row-wise ``= ANY (subquery)``, which is the hashed SubPlan the
    # planner cannot fold into a bitmap.
    tagged = cast(
        select(func.array_agg(MemoryBlobTag.blob_id))
        .where(MemoryBlobTag.tag_id == project_id)
        .scalar_subquery(),
        ARRAY(PG_UUID(as_uuid=True)),
    )
    return or_(
        MemoryBlob.project_id == project_id,
        MemoryBlob.id == any_(tagged),
        MemoryBlob.reach == Reach.workspace.value,
    )


async def _visible_tag_ids(session: AsyncSession, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
    """Subset of ``ids`` that are tags visible in the current tenant
    (RLS scopes ``tags`` to the org): guards explicit tags so a caller
    cannot link a blob to another workspace's tag."""
    if not ids:
        return set()
    rows = await session.execute(select(Tag.id).where(Tag.id.in_(list(ids))))
    return set(rows.scalars().all())


async def _refuse_contradicting_project_tags(
    session: AsyncSession, *, project_id: uuid.UUID | None, tag_ids: set[uuid.UUID]
) -> None:
    """A blob names at most one project, and its tag and its scalar agree.

    Under the membership perimeter (ADR-0114) a blob whose scalar names one
    project and whose tag names another would be a member of both, and one
    carrying two project tags would be a member of two: neither has an answer
    to "which project is this". Refused, as a task or a note refuses a second
    project (docs/adr/0003). Agreement, a tag alone at the NULL perimeter (the
    shape of task and email blobs), and the scalar alone are all accepted.

    The tag is not turned into the scalar when only the tag is given. Moving
    such a blob out of the NULL perimeter would take it out of the org-wide
    search that reads that perimeter, and membership already puts it in its
    project; deriving would be a second rule for where a blob lives.
    """
    if not tag_ids:
        return
    projects = set(
        (
            await session.execute(
                select(Tag.id).where(Tag.id.in_(list(tag_ids)), Tag.kind == TagKind.project)
            )
        )
        .scalars()
        .all()
    )
    if len(projects) > 1 or (projects and project_id is not None and project_id not in projects):
        raise UnprocessableError(
            MessageCode.MEMORY_PROJECT_TAG_MISMATCH,
            project_id=str(project_id) if project_id is not None else "none",
            project_tags=", ".join(sorted(str(t) for t in projects)),
        )


async def _inherited_tag_ids(
    session: AsyncSession, sources: Sequence[tuple[str, str]]
) -> set[uuid.UUID]:
    """Tags inherited from the provenance: a blob derived from tagged
    sources keeps their tags. Only kinds that actually carry tags in
    the schema contribute (today: ``task`` via ``task_tags``)."""
    task_ids: list[uuid.UUID] = []
    for kind, sid in sources:
        if kind != "task":
            continue
        try:
            task_ids.append(uuid.UUID(sid))
        except ValueError:
            continue
    if not task_ids:
        return set()
    rows = await session.execute(select(TaskTag.tag_id).where(TaskTag.task_id.in_(task_ids)))
    return set(rows.scalars().all())


async def _attach_blob_tags(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    blob_id: uuid.UUID,
    tag_ids: set[uuid.UUID],
) -> None:
    """Link a freshly written blob to a deduplicated tag set."""
    for tid in tag_ids:
        session.add(MemoryBlobTag(blob_id=blob_id, org_id=org_id, tag_id=tid))
    if tag_ids:
        await session.flush()


async def tags_by_blob(
    session: AsyncSession, *, blob_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[Tag]]:
    """Batched blob -> tags (chips in search results, no N+1)."""
    out: dict[uuid.UUID, list[Tag]] = {}
    if not blob_ids:
        return out
    rows = await session.execute(
        select(MemoryBlobTag.blob_id, Tag)
        .join(Tag, Tag.id == MemoryBlobTag.tag_id)
        .where(MemoryBlobTag.blob_id.in_(list(blob_ids)))
    )
    for bid, tag in rows.all():
        out.setdefault(bid, []).append(tag)
    return out


async def _refuse_lost_task_sources(
    session: AsyncSession, sources: Sequence[tuple[str, str]]
) -> None:
    """Refuse a memory that names as its source a task the caller's worker
    lost and has not taken again (migration 0098): it is written for that
    task, and could mislead whoever holds it now. Judged by the database's
    own rule (``task_write_refuse_lost``), called here rather than by a
    trigger on ``blob_sources``, which the search index also writes for
    tasks other than the one a caller writes on. A source id that is not a
    task's id names no task, and is not judged."""
    tasks: list[uuid.UUID] = []
    for kind, sid in sources:
        if kind != "task":
            continue
        try:
            tasks.append(uuid.UUID(str(sid)))
        except ValueError:
            continue
    for task_id in tasks:
        await session.execute(select(func.task_write_refuse_lost(cast(task_id, PG_UUID))))


#: The memory channel whose writes must state their reach (docs/adr/0123):
#: the channel agents write lessons, decisions and state facts on, where a
#: silent default is how one lesson became two copies in two projects.
AGENT_CHANNEL_KEY = "agent"

#: Recall snippet caps shared across MCP, REST, and CLI so every surface
#: agrees on what a recall index carries (task 53d0e70c).
RECALL_SNIPPET_CHARS = 500
WHOAMI_RECALL_SNIPPET_CHARS = 200

#: Cosine similarity (bge-m3, normalised vectors) at or above which a write
#: is the same memory as an existing one (docs/adr/0123).
#:
#: Measured by ``scripts/measure_dedup_threshold.py docs-history --rev
#: 85c1274c`` (bge-m3 checkpoint 5617a9f6, 2026-12-16): paragraph pairs from
#: this repository's decision records, read-only and public, so anyone can
#: rerun it. Pairs that must stay two never reached 0.97: a paragraph against
#: the section containing it (300 pairs, max 0.9631, ADR-0083 section 2) and
#: two neighbouring paragraphs of one section (300 pairs, max 0.8418). A
#: paragraph edited by one sentence (114 pairs, must merge) is at or above
#: 0.98 in 67 cases, 0.97 in 76, 0.95 in 89 (median 0.9853). 0.98 keeps a
#: margin of 0.017 above the highest pair of distinct memories; 0.97 would
#: merge 9 more edits of 114 with a margin of 0.007. Kept at 0.98 because a
#: wrong merge replaces a text, while a missed one leaves a second row.
#:
#: Not covered: the sample is decision-record prose, not memories. A larger
#: revision of one paragraph (118 pairs, 44 at or above 0.98) overlaps the
#: edits, so whether a rewrite merges is not something any threshold decides.
#: The population the threshold acts on is measured by the script's ``db``
#: mode, read-only in the backend pod. In production on 2026-12-16: 48 free
#: memories, 497 pairs, one at or above 0.9 (the known twins, 0.9923); too few
#: pairs to bound wrong merges, so the sample above still decides. Rerun past
#: 500 free memories or after a reported wrong merge.
#: The figures this comment cited before (122 memories, 7 381 pairs) are
#: withdrawn: their selection and pairs were never recorded, and 24 + 97 is
#: 121.
DEDUP_MIN_SIMILARITY = 0.98

#: How many nearest neighbours a write compares itself with. The first is
#: almost always the one; the rest exist so that a neighbour this write may
#: not merge with (another project's state fact) does not hide one it may.
_DEDUP_NEIGHBOURS = 5


def reach_of(value: str) -> Reach:
    """The reach a caller named. An unknown value is refused rather than
    read as the default, so a typo never files a lesson as a project fact."""
    try:
        return Reach(value)
    except ValueError:
        raise UnprocessableError(
            MessageCode.MEMORY_REACH_INVALID,
            reach=value,
            allowed=", ".join(r.value for r in Reach),
        ) from None


def parse_reach(value: str | None) -> Reach | None:
    """``reach_of``, or None when the caller named no reach."""
    return None if value is None else reach_of(value)


def search_perimeter(project_id: uuid.UUID | None, *, no_project: bool) -> ProjectScope:
    """The perimeter a memory search surface asks for (docs/adr/0123).

    One meaning of "no project" on every surface: a search that names no
    project searches every project, as the unified search does. The blobs
    written in no project are an explicit filter (``no_project``), which
    names no project by definition and so cannot be combined with one."""
    if no_project:
        if project_id is not None:
            raise UnprocessableError(MessageCode.MEMORY_PERIMETER_AMBIGUOUS)
        return None
    return ANY_PROJECT if project_id is None else project_id


def _wider(a: Reach, b: Reach) -> Reach:
    return Reach.workspace if Reach.workspace in (a, b) else Reach.project


@dataclass(frozen=True)
class NearDuplicate:
    """A memory this write resembles, reported to the writer."""

    blob_id: uuid.UUID
    origin_project_id: uuid.UUID | None
    reach: Reach
    similarity: float


@dataclass(frozen=True)
class WriteOutcome:
    """What a memory write did.

    ``merged_into`` is set when the write was a near-duplicate of an existing
    memory and updated it instead of inserting (``blob`` is then that
    memory). ``similar_elsewhere`` lists near-duplicates the write could not
    merge with because both are facts of their own project in two different
    projects: the writer may widen one of them instead of keeping both."""

    blob: MemoryBlob
    merged_into: NearDuplicate | None = None
    similar_elsewhere: tuple[NearDuplicate, ...] = ()


async def _origins(
    session: AsyncSession, blobs: Sequence[MemoryBlob]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """A blob's origin project: its scalar, else its project tag (ADR-0114:
    a blob names at most one, and the database refuses two)."""
    out: dict[uuid.UUID, uuid.UUID | None] = {b.id: b.project_id for b in blobs}
    untagged = [b.id for b in blobs if b.project_id is None]
    if untagged:
        rows = await session.execute(
            select(MemoryBlobTag.blob_id, MemoryBlobTag.tag_id).where(
                MemoryBlobTag.blob_id.in_(untagged),
                MemoryBlobTag.tag_kind == TagKind.project,
            )
        )
        for blob_id, tag_id in rows.all():
            out[blob_id] = tag_id
    return out


async def origin_project_names(
    session: AsyncSession, blobs: Sequence[MemoryBlob]
) -> dict[uuid.UUID, str | None]:
    """Blob id -> the name of the project it comes from (None: no project).

    One definition for every surface that labels a recalled memory with its
    origin, which is what makes a ``workspace`` hit from another project
    readable as such. A project whose tag is gone is named by its id rather
    than dropped, because None means "no project" and that blob has one."""
    origins = await _origins(session, blobs)
    ids = {p for p in origins.values() if p is not None}
    names: dict[uuid.UUID, str] = {}
    if ids:
        rows = await session.execute(
            select(Tag.id, Tag.name).where(Tag.id.in_(list(ids)), Tag.kind == TagKind.project)
        )
        names = {tid: name for tid, name in rows.all()}
    return {
        bid: (None if pid is None else names.get(pid, f"unknown project {str(pid)[:8]}"))
        for bid, pid in origins.items()
    }


async def author_kinds_by_identity(
    session: AsyncSession, identity_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """Identity id -> ``'user'`` or ``'ai_assistant'``, in one batch query."""
    unique = list(dict.fromkeys(identity_ids))
    if not unique:
        return {}
    from mycelium_core.models.identity import Identity

    rows = await session.execute(select(Identity.id, Identity.kind).where(Identity.id.in_(unique)))
    return {
        ident_id: kind.value if hasattr(kind, "value") else str(kind)
        for ident_id, kind in rows.all()
    }


@dataclass(frozen=True, slots=True)
class RecallEntry:
    """Compact recall projection shared by ``whoami``, REST, CLI, and task
    context composition (task 53d0e70c).

    Carries only what a reader needs to decide whether to open a memory
    (``id``, ``origin``, ``date``, ``author``, ``reach``, ``text``, plus
    truncation length when cut). Tags are loaded and emitted only when
    explicitly requested (``include_tags=True``) or via ``memory_get_blob``.
    """

    id: uuid.UUID
    origin: str | None
    date: str
    author: str | None
    reach: str
    text: str
    text_truncated: bool = False
    text_chars: int | None = None
    tags: tuple[Tag, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": str(self.id),
            "origin": self.origin,
            "date": self.date,
            "author": self.author,
            "reach": self.reach,
            "text": self.text,
        }
        if self.text_truncated:
            out["text_truncated"] = True
            out["text_chars"] = self.text_chars
        if self.tags is not None:
            out["tags"] = [
                {
                    "id": str(g.id),
                    "kind": g.kind.value,
                    "name": g.name,
                    **({"color": g.color} if g.color is not None else {}),
                }
                for g in self.tags
            ]
        return {k: v for k, v in out.items() if v is not None}


async def project_recall(
    session: AsyncSession,
    blobs: Sequence[MemoryBlob],
    *,
    snippet_chars: int | None = WHOAMI_RECALL_SNIPPET_CHARS,
    include_tags: bool = False,
) -> list[RecallEntry]:
    """Project recalled memory blobs into the single compact wire shape.

    One implementation site for MCP ``whoami``, REST ``/memory/recall``, CLI
    ``memory recall``, and task-context builders. When ``include_tags`` is
    False, tag rows are not queried at all.
    """
    if not blobs:
        return []
    origins = await origin_project_names(session, blobs)
    author_kinds = await author_kinds_by_identity(
        session, [b.created_by for b in blobs if b.created_by is not None]
    )
    tagmap: dict[uuid.UUID, list[Tag]] = (
        await tags_by_blob(session, blob_ids=[b.id for b in blobs]) if include_tags else {}
    )
    entries: list[RecallEntry] = []
    for b in blobs:
        full_text = b.text or ""
        truncated = snippet_chars is not None and len(full_text) > snippet_chars
        entries.append(
            RecallEntry(
                id=b.id,
                origin=origins.get(b.id),
                date=b.created_at.date().isoformat(),
                author=author_kinds.get(b.created_by) if b.created_by is not None else None,
                reach=b.reach,
                text=full_text[:snippet_chars] if truncated else full_text,
                text_truncated=truncated,
                text_chars=len(full_text) if truncated else None,
                tags=tuple(tagmap.get(b.id, ())) if include_tags else None,
            )
        )
    return entries


def agent_lane_query(handle: str | None) -> str:
    """What a bootstrap asks the agent lane when nobody said what the session
    is about. It does not ask for the state of the work: a search returns the
    few nearest texts, and a step that is not among them reads as not done.
    State is read from the tasks' tables (``startup_context``)."""
    return f"{handle or 'agent'} memory index protocol"


async def recall_agent_lane(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    handle: str | None,
    operation_id: str,
    limit: int = 5,
    snippet_chars: int | None = WHOAMI_RECALL_SNIPPET_CHARS,
    include_tags: bool = False,
) -> list[RecallEntry]:
    """Bootstrap recall over the agent memory lane, projected once via
    :func:`project_recall`."""
    hits, _meta = await retrieve_with_meta(
        session,
        org_id=org_id,
        actor_id=actor_id,
        project_id=ANY_PROJECT,
        query=agent_lane_query(handle),
        operation_id=operation_id,
        limit=limit,
        channel_key=AGENT_CHANNEL_KEY,
    )
    return await project_recall(
        session,
        [h.blob for h in hits],
        snippet_chars=snippet_chars,
        include_tags=include_tags,
    )


async def _is_agent_channel(session: AsyncSession, channel_id: uuid.UUID | None) -> bool:
    if channel_id is None:
        return False
    key = (
        await session.execute(select(Tag.system_key).where(Tag.id == channel_id))
    ).scalar_one_or_none()
    return key == AGENT_CHANNEL_KEY


async def _wants_agent_channel(session: AsyncSession, tag_ids: set[uuid.UUID]) -> bool:
    """True when any requested tag facet is the workspace's ``agent`` channel,
    whether passed via ``channel_key``, ``channel_tag_id``, or ``tag_ids``."""
    if not tag_ids:
        return False
    found = (
        await session.execute(
            select(Tag.id)
            .where(
                Tag.id.in_(tag_ids),
                Tag.kind == TagKind.memory_channel,
                Tag.system_key == AGENT_CHANNEL_KEY,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return found is not None


def is_free_memory() -> ColumnElement[bool]:
    """The blob is a free memory, not the index of something.

    A task, a note part and a comment are indexed as blobs in this table,
    each bound to its source by a pointer row and rewritten by the next sync
    of that source. Such a blob is not a memory a caller wrote: merging into
    it is overwritten by that sync, deleting it as a copy unindexes its
    source (and the survivor would take the source, and be erased with it),
    and widening its reach serves a task's text to every project as a
    lesson. Every path that treats a blob as a memory reads this one
    predicate (docs/adr/0123): the write-time deduplication, the merge of a
    copy and the change of reach. A new kind of index adds its pointer
    here."""
    return and_(
        *(
            ~select(pointer.blob_id).where(pointer.blob_id == MemoryBlob.id).exists()
            for pointer in (TaskIndexPointer, NotePartIndexPointer, CommentIndexPointer)
        )
    )


async def _refuse_index_blobs(session: AsyncSession, blob_ids: Sequence[uuid.UUID]) -> None:
    """Refuse, naming the first in ``blob_ids`` order, a blob that indexes
    something (``is_free_memory``)."""
    indexes = set(
        (
            await session.execute(
                select(MemoryBlob.id).where(MemoryBlob.id.in_(list(blob_ids)), ~is_free_memory())
            )
        )
        .scalars()
        .all()
    )
    for blob_id in blob_ids:
        if blob_id in indexes:
            raise UnprocessableError(MessageCode.MEMORY_INDEX_BLOB, blob=str(blob_id))


async def _nearest_memories(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    namespace: str,
    vector: list[float],
    model_id: str,
) -> list[tuple[MemoryBlob, float]]:
    """The memories of the whole workspace nearest to ``vector``, with their
    cosine similarity, most similar first.

    Every project, on purpose (docs/adr/0123): the duplicate a write must
    find is the one written in another project. Only free memories are
    neighbours (``is_free_memory``)."""
    await session.execute(sa_text("SET LOCAL hnsw.iterative_scan = strict_order"))
    dist = MemoryBlob.embedding.max_inner_product(vector)
    rows = (
        await session.execute(
            select(MemoryBlob, dist)
            .where(
                MemoryBlob.org_id == org_id,
                MemoryBlob.namespace == namespace,
                MemoryBlob.embedding.is_not(None),
                MemoryBlob.model_id == model_id,
                is_free_memory(),
            )
            .order_by(dist, MemoryBlob.id)
            .limit(_DEDUP_NEIGHBOURS)
        )
    ).all()
    # ``<#>`` is the negated inner product; on normalised vectors the inner
    # product is the cosine.
    return [(blob, -float(d)) for blob, d in rows]


async def _absorb(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    survivor: MemoryBlob,
    reach: Reach,
    sources: Sequence[tuple[str, str]],
    tag_ids: set[uuid.UUID],
    action: str,
    diff: dict[str, str],
) -> None:
    """Fold sources, tags and reach into ``survivor``.

    Project tags are not carried over: the survivor keeps its own origin, and
    a second project tag is what the database refuses (migration 0081)."""
    survivor.reach = _wider(Reach(survivor.reach), reach).value
    have_sources: set[tuple[str, str]] = {
        (k, s)
        for k, s in (
            await session.execute(
                select(BlobSource.source_kind, BlobSource.source_id).where(
                    BlobSource.blob_id == survivor.id
                )
            )
        ).all()
    }
    for kind, sid in sources:
        if (kind, sid) not in have_sources:
            session.add(
                BlobSource(blob_id=survivor.id, org_id=org_id, source_kind=kind, source_id=sid)
            )
            have_sources.add((kind, sid))
    have_tags = set(
        (
            await session.execute(
                select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == survivor.id)
            )
        )
        .scalars()
        .all()
    )
    project_tags = set(
        (
            await session.execute(
                select(Tag.id).where(Tag.id.in_(list(tag_ids)), Tag.kind == TagKind.project)
            )
        )
        .scalars()
        .all()
        if tag_ids
        else []
    )
    await _attach_blob_tags(
        session, org_id=org_id, blob_id=survivor.id, tag_ids=tag_ids - have_tags - project_tags
    )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="memory_blob",
        entity_id=survivor.id,
        action=action,
        diff=diff,
    )


async def write_memory(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID | None,
    text_body: str,
    operation_id: str,
    namespace: str = "note",
    sources: Sequence[tuple[str, str]] = (),
    importance: Decimal = Decimal(0),
    tag_ids: Sequence[uuid.UUID] = (),
    channel_tag_id: uuid.UUID | None = None,
    channel_key: str | None = None,
    embedder: Embedder | None = None,
    chunker: Chunker | None = None,
    language: str | None = None,
    created_by_identity_id: uuid.UUID | None = None,
    origin_model_id: str | None = None,
    reach: Reach | None = None,
    dedupe: bool = False,
    idempotency_key: str | None = None,
) -> WriteOutcome:
    """Write a memory blob (or N blobs if the text is chunked).

    Long ``namespace='note'`` text is split into paragraph-sized
    chunks (task `bbc21aa1`); each chunk gets its own blob + own
    BlobSource(chunk_index=i). The outcome carries the FIRST chunk's
    blob -- callers that need every chunk can read them back via
    ``blob_sources.source_id``. Short text and other namespaces stay
    single-vector (WholeChunker), so the legacy contract is preserved.

    ``chunker`` is the explicit override: pass a Chunker instance to
    force a strategy regardless of the namespace/length heuristic.

    ``language`` is the explicit text-search config for the row's stemmed
    FTS (task b1baaf52); when omitted it is detected per chunk and falls
    back to 'simple' (no stemming) for short/ambiguous text.

    ``reach`` (docs/adr/0123) is required on the agent channel and defaults
    to ``project`` elsewhere. ``dedupe`` is what the memory-write surfaces
    pass: a single-chunk write whose nearest memory in the WHOLE workspace is
    at least ``DEDUP_MIN_SIMILARITY`` updates that memory instead of
    inserting a second one, when both share an origin or either has reach
    ``workspace``. The newer text replaces the older: a near-duplicate is
    most often the same memory restated with a correction, and keeping the
    older wording would drop the correction. Writes are serialised per
    workspace while they look, so two overlapping copies cannot both miss
    each other.
    """
    from mycelium_core.services.chunker import pick_chunker
    from mycelium_core.services.fts_language import (
        detect_fts_language,
        normalize_fts_language,
    )

    await require_role(session, org_id, actor_id, Role.member)
    await _refuse_lost_task_sources(session, sources)
    # ``operation_id`` is not the key: it names the metered operation, and a
    # caller is free to reuse it across writes (billing charges it once).
    # ``idempotency_key`` names the write, so a retry after a lost answer
    # returns the first blob instead of a twin (task 35f3f3a9). Measured on
    # 2.6 at c25732d6: two calls with one operation_id wrote two blobs.
    claimed = await idempotency.claim_create(
        session,
        org_id=org_id,
        actor_id=actor_id,
        operation="memory.write",
        idempotency_key=idempotency_key,
        request={
            "project_id": project_id,
            "text": text_body,
            "namespace": namespace,
            "sources": sorted([list(src) for src in sources]),
            "importance": importance,
            "tag_ids": sorted(str(t) for t in tag_ids),
            "channel_tag_id": channel_tag_id,
            "channel_key": channel_key,
            "language": language,
            "origin_model_id": origin_model_id,
            "reach": None if reach is None else reach.value,
            "dedupe": dedupe,
        },
    )
    if claimed is not None and claimed.created_id is not None:
        # The replay returns the blob the first call left, which is the
        # memory it merged into when it deduplicated; what the first answer
        # said about the merge is not stored, so the replay does not repeat it.
        return WriteOutcome(blob=await get_blob(session, org_id=org_id, blob_id=claimed.created_id))
    # A memory written from a note holds text of what that note came from:
    # cited too, so the erasure of the origin finds it after the note it
    # names is deleted for good (docs/adr/0106).
    sources = await note_lineage.cited_with_origins(session, sources)
    # Default the authoring identity to the actor's USER identity (migration
    # 0085). The MCP server overrides this with the ai_assistant identity when
    # the write came in through an agent token, so a blob's ``created_by`` is
    # the real author, not merely the token-owner. NULL only if the actor has
    # no materialised identity (legacy / backfill).
    if created_by_identity_id is None:
        created_by_identity_id = (
            await session.execute(
                select(Identity.id).where(
                    Identity.org_id == org_id,
                    Identity.user_id == actor_id,
                    Identity.kind == IdentityKind.user,
                )
            )
        ).scalar_one_or_none()
    channel_id = await _resolve_channel_tag_id(
        session, org_id=org_id, channel_tag_id=channel_tag_id, channel_key=channel_key
    )
    if reach is None:
        if await _is_agent_channel(session, channel_id):
            raise UnprocessableError(MessageCode.MEMORY_REACH_REQUIRED, channel=AGENT_CHANNEL_KEY)
        reach = Reach.project
    from mycelium_core.services.embedder_resolver import resolve_hosted_embedder

    emb = embedder or get_embedder()
    expected = EMBED_DIM
    expected_hosted = EMBED_DIM_HOSTED
    selected = chunker or pick_chunker(namespace=namespace, text=text_body)
    pieces = selected.chunks(text_body)
    # Cache tag computation outside the loop: explicit/channel/inherited
    # don't change per chunk so we compute them once.
    explicit = await _visible_tag_ids(session, tag_ids)
    inherited = await _inherited_tag_ids(session, sources)
    channel = {channel_id} if channel_id is not None else set()
    all_tags = explicit | inherited | channel
    await _refuse_contradicting_project_tags(session, project_id=project_id, tag_ids=all_tags)
    looks_for_duplicates = dedupe and len(pieces) == 1
    if looks_for_duplicates:
        # One lock per workspace for the look-then-write: the transaction of a
        # memory write is short, and without it two sessions writing the same
        # lesson at once both find nothing and both insert.
        await session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(f"memory-dedupe:{org_id}", 0)))
        )

    # Optional HOSTED tier: when the org has a hosted embedder, every write
    # also populates embedding_hosted (metered on the org's basis) so search
    # fuses both tiers immediately. None => local-only writes.
    hosted = await resolve_hosted_embedder(session, org_id)
    hosted_emb = hosted[0] if hosted is not None else None
    hosted_basis = hosted[1] if hosted is not None else CostBasis.local

    first_blob: MemoryBlob | None = None
    first_similar: tuple[NearDuplicate, ...] = ()
    for piece in pieces:
        result = await _safe_embed(emb, piece.text, side=EmbedSide.document)
        if result is not None and len(result.vector) != expected:
            raise DomainError(MessageCode.MEMORY_DIM_MISMATCH, expected=str(expected))
        if result is not None:
            await billing.meter_if_billable(
                session,
                org_id=org_id,
                actor_id=actor_id,
                operation_id=operation_id,
                op="embed",
                model_id=result.model_id,
                units_in=Decimal(result.tokens),
                basis=CostBasis.local,
            )
        # Hosted tier: populate embedding_hosted when the org has a hosted
        # embedder. A dim mismatch is a misconfiguration (the column type is
        # fixed); surface it. The local write above already succeeded so the
        # row stays searchable in keyword + local semantic regardless.
        result_hosted = (
            await _safe_embed(hosted_emb, piece.text, side=EmbedSide.document)
            if hosted_emb is not None
            else None
        )
        if result_hosted is not None and len(result_hosted.vector) != expected_hosted:
            raise DomainError(MessageCode.MEMORY_DIM_MISMATCH, expected=str(expected_hosted))
        if result_hosted is not None:
            await billing.meter_if_billable(
                session,
                org_id=org_id,
                actor_id=actor_id,
                operation_id=operation_id,
                op="embed_hosted",
                model_id=result_hosted.model_id,
                units_in=Decimal(result_hosted.tokens),
                basis=hosted_basis,
            )
        now = dt.datetime.now(tz=dt.UTC)
        fts_lang = (
            normalize_fts_language(language)
            if language is not None
            else detect_fts_language(piece.text)
        )
        if looks_for_duplicates and result is not None:
            merged, similar_elsewhere = await _merge_if_duplicate(
                session,
                org_id=org_id,
                actor_id=actor_id,
                namespace=namespace,
                project_id=project_id,
                all_tags=all_tags,
                reach=reach,
                sources=sources,
                text_body=piece.text,
                fts_lang=fts_lang,
                result=result,
                result_hosted=result_hosted,
                now=now,
            )
            if merged is not None:
                await idempotency.record_created(session, claimed, merged.blob.id)
                return merged
        else:
            similar_elsewhere = ()
        blob = MemoryBlob(
            org_id=org_id,
            project_id=project_id,
            namespace=namespace,
            tier="hot",
            text=piece.text,
            fts_language=fts_lang,
            embedding=result.vector if result is not None else None,
            model_id=result.model_id if result is not None else _NO_EMBED_MODEL,
            dim=len(result.vector) if result is not None else expected,
            embedding_hosted=result_hosted.vector if result_hosted is not None else None,
            model_id_hosted=result_hosted.model_id if result_hosted is not None else None,
            dim_hosted=len(result_hosted.vector) if result_hosted is not None else None,
            access_count=1,
            last_accessed_at=now,
            importance=importance,
            access_score=importance,
            created_by=created_by_identity_id,
            origin_model_id=origin_model_id,
            reach=reach.value,
        )
        session.add(blob)
        await session.flush()
        for kind, sid in sources:
            session.add(
                BlobSource(
                    blob_id=blob.id,
                    org_id=org_id,
                    source_kind=kind,
                    source_id=sid,
                    chunk_index=piece.index,
                )
            )
        await session.flush()
        await _attach_blob_tags(session, org_id=org_id, blob_id=blob.id, tag_ids=all_tags)
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="memory_blob",
            entity_id=blob.id,
            action="write",
            diff={"chunk_index": str(piece.index)} if len(pieces) > 1 else None,
        )
        if first_blob is None:
            first_blob = blob
            first_similar = similar_elsewhere
    if first_blob is None:
        # pick_chunker guarantees a non-empty list (WholeChunker
        # returns [Chunk(text=input, 0)] even for empty input), so
        # this branch is unreachable; raise rather than return a
        # spurious value so a future refactor can't silently corrupt
        # the contract.
        raise RuntimeError("chunker produced no chunks")
    await idempotency.record_created(session, claimed, first_blob.id)
    return WriteOutcome(blob=first_blob, similar_elsewhere=first_similar)


async def _merge_if_duplicate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    namespace: str,
    project_id: uuid.UUID | None,
    all_tags: set[uuid.UUID],
    reach: Reach,
    sources: Sequence[tuple[str, str]],
    text_body: str,
    fts_lang: str,
    result: EmbedResult,
    result_hosted: EmbedResult | None,
    now: dt.datetime,
) -> tuple[WriteOutcome | None, tuple[NearDuplicate, ...]]:
    """Update the nearest memory when this write duplicates it, and return
    what was done; otherwise None, with the near-duplicates it could not
    merge with."""
    near = [
        (b, sim)
        for b, sim in await _nearest_memories(
            session,
            org_id=org_id,
            namespace=namespace,
            vector=result.vector,
            model_id=result.model_id,
        )
        if sim >= DEDUP_MIN_SIMILARITY
    ]
    if not near:
        return None, ()
    origins = await _origins(session, [b for b, _ in near])
    own_origin = project_id
    if own_origin is None and all_tags:
        own_origin = (
            await session.execute(
                select(Tag.id).where(Tag.id.in_(list(all_tags)), Tag.kind == TagKind.project)
            )
        ).scalar_one_or_none()
    elsewhere: list[NearDuplicate] = []
    for survivor, sim in near:
        found = NearDuplicate(
            blob_id=survivor.id,
            origin_project_id=origins[survivor.id],
            reach=Reach(survivor.reach),
            similarity=round(sim, 4),
        )
        mergeable = (
            origins[survivor.id] == own_origin
            or survivor.reach == Reach.workspace.value
            or reach is Reach.workspace
        )
        if not mergeable:
            elsewhere.append(found)
            continue
        survivor.text = text_body
        survivor.fts_language = fts_lang
        survivor.embedding = result.vector
        survivor.model_id = result.model_id
        survivor.dim = len(result.vector)
        if result_hosted is not None:
            survivor.embedding_hosted = result_hosted.vector
            survivor.model_id_hosted = result_hosted.model_id
            survivor.dim_hosted = len(result_hosted.vector)
        survivor.access_count = (survivor.access_count or 0) + 1
        survivor.last_accessed_at = now
        await _absorb(
            session,
            org_id=org_id,
            actor_id=actor_id,
            survivor=survivor,
            reach=reach,
            sources=sources,
            tag_ids=all_tags,
            action="deduplicate",
            diff={
                "similarity": f"{sim:.4f}",
                "written_in": str(own_origin) if own_origin is not None else "none",
            },
        )
        merged = WriteOutcome(blob=survivor, merged_into=found, similar_elsewhere=tuple(elsewhere))
        return merged, tuple(elsewhere)
    return None, tuple(elsewhere)


async def write_blob(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID | None,
    text_body: str,
    operation_id: str,
    namespace: str = "note",
    sources: Sequence[tuple[str, str]] = (),
    importance: Decimal = Decimal(0),
    tag_ids: Sequence[uuid.UUID] = (),
    channel_tag_id: uuid.UUID | None = None,
    channel_key: str | None = None,
    embedder: Embedder | None = None,
    chunker: Chunker | None = None,
    language: str | None = None,
    created_by_identity_id: uuid.UUID | None = None,
    origin_model_id: str | None = None,
    reach: Reach | None = None,
) -> MemoryBlob:
    """``write_memory`` without deduplication, for the writers that file a
    derived blob (consolidation, rechunking, ingestion) rather than a memory
    someone states. Returns the first chunk's blob."""
    outcome = await write_memory(
        session,
        org_id=org_id,
        actor_id=actor_id,
        project_id=project_id,
        text_body=text_body,
        operation_id=operation_id,
        namespace=namespace,
        sources=sources,
        importance=importance,
        tag_ids=tag_ids,
        channel_tag_id=channel_tag_id,
        channel_key=channel_key,
        embedder=embedder,
        chunker=chunker,
        language=language,
        created_by_identity_id=created_by_identity_id,
        origin_model_id=origin_model_id,
        reach=reach,
    )
    return outcome.blob


async def set_reach(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    blob_id: uuid.UUID,
    reach: Reach,
    expected_reach: Reach,
) -> MemoryBlob:
    """Change how far one memory is recalled from, in place (docs/adr/0123).

    Widening a lesson found useful in another project is this update, never
    a copy: a copy is the second memory that diverges from the first.
    Narrowing is the same update, for a fact that was filed as travelling by
    mistake. The caller presents the reach it read; a memory whose reach
    changed since is refused with the current one, so two sessions cannot
    undo each other without seeing it. The row is locked for the compare.
    A blob that indexes a task, a note part or a comment is not a memory
    and is refused (``is_free_memory``)."""
    await require_role(session, org_id, actor_id, Role.member)
    blob = (
        await session.execute(select(MemoryBlob).where(MemoryBlob.id == blob_id).with_for_update())
    ).scalar_one_or_none()
    if blob is None:
        raise NotFoundError(MessageCode.MEMORY_NOT_FOUND)
    await _refuse_index_blobs(session, [blob.id])
    if blob.reach != expected_reach.value:
        raise ConflictError(
            MessageCode.MEMORY_REACH_CHANGED, current=blob.reach, expected=expected_reach.value
        )
    if blob.reach == reach.value:
        return blob
    before = blob.reach
    blob.reach = reach.value
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="memory_blob",
        entity_id=blob.id,
        action="set_reach",
        diff={"reach": f"{before} -> {reach.value}"},
    )
    return blob


async def lock_merge_pair(
    session: AsyncSession, *, survivor_id: uuid.UUID, duplicate_id: uuid.UUID
) -> tuple[MemoryBlob, MemoryBlob]:
    """The survivor and the copy of a merge, locked, or the refusal: one id
    named twice (``memory.merge_same``, before any read, since "delete the
    copy" would delete the survivor), either blob missing from this
    workspace, or either one an index rather than a free memory
    (``is_free_memory``). The merge and its dry run
    (scripts/memory_merge_duplicate.py) both call this, so a dry run never
    promises what the merge refuses."""
    if survivor_id == duplicate_id:
        raise UnprocessableError(MessageCode.MEMORY_MERGE_SAME, blob=str(survivor_id))
    rows = (
        (
            await session.execute(
                select(MemoryBlob)
                .where(MemoryBlob.id.in_([survivor_id, duplicate_id]))
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    by_id = {b.id: b for b in rows}
    if survivor_id not in by_id or duplicate_id not in by_id:
        raise NotFoundError(MessageCode.MEMORY_NOT_FOUND)
    await _refuse_index_blobs(session, [survivor_id, duplicate_id])
    return by_id[survivor_id], by_id[duplicate_id]


async def merge_duplicate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    survivor_id: uuid.UUID,
    duplicate_id: uuid.UUID,
    reach: Reach,
    text_body: str | None = None,
    operation_id: str,
    embedder: Embedder | None = None,
) -> MemoryBlob:
    """Fold an existing copy into the memory that survives it, and delete
    the copy: the repair for two copies written before deduplication
    existed (docs/adr/0123). The survivor keeps its origin and takes the
    copy's sources and tags (not its project tag), the wider of ``reach``
    and its own, and ``text_body`` when given, re-embedded as a write is.
    The pair is checked by ``lock_merge_pair``."""
    from mycelium_core.services.fts_language import detect_fts_language

    await require_role(session, org_id, actor_id, Role.member)
    survivor, duplicate = await lock_merge_pair(
        session, survivor_id=survivor_id, duplicate_id=duplicate_id
    )
    dup_sources = [
        (k, s)
        for k, s in (
            await session.execute(
                select(BlobSource.source_kind, BlobSource.source_id).where(
                    BlobSource.blob_id == duplicate.id
                )
            )
        ).all()
    ]
    dup_tags = set(
        (
            await session.execute(
                select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == duplicate.id)
            )
        )
        .scalars()
        .all()
    )
    if text_body is not None:
        result = await _safe_embed(embedder or get_embedder(), text_body, side=EmbedSide.document)
        if result is not None:
            if len(result.vector) != EMBED_DIM:
                raise DomainError(MessageCode.MEMORY_DIM_MISMATCH, expected=str(EMBED_DIM))
            await billing.meter_if_billable(
                session,
                org_id=org_id,
                actor_id=actor_id,
                operation_id=operation_id,
                op="embed",
                model_id=result.model_id,
                units_in=Decimal(result.tokens),
                basis=CostBasis.local,
            )
        survivor.text = text_body
        survivor.fts_language = detect_fts_language(text_body)
        survivor.embedding = result.vector if result is not None else None
        survivor.model_id = result.model_id if result is not None else _NO_EMBED_MODEL
        # The hosted vector described the old text; the backfill re-derives it.
        survivor.embedding_hosted = None
        survivor.model_id_hosted = None
        survivor.dim_hosted = None
    await session.execute(
        delete(MemoryBlob).where(MemoryBlob.id == duplicate.id, MemoryBlob.org_id == org_id)
    )
    await session.flush()
    await _absorb(
        session,
        org_id=org_id,
        actor_id=actor_id,
        survivor=survivor,
        reach=reach,
        sources=dup_sources,
        tag_ids=dup_tags,
        action="merge_duplicate",
        diff={"duplicate": str(duplicate_id)},
    )
    return survivor


def resolve_rerank_budget_ms(requested: int | None) -> int:
    """The rerank budget a call gets: what it asked for, else the deployment
    default, never above the deployment ceiling and never negative. One
    function so that a search running several retrievals can split ONE budget
    between them instead of granting each the whole of it."""
    from mycelium_core.config import get_settings as _get_settings

    settings = _get_settings()
    budget = settings.reranker_budget_ms if requested is None else requested
    return max(0, min(budget, settings.reranker_budget_max_ms))


async def retrieve_with_meta(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: ProjectScope,
    query: str,
    operation_id: str,
    limit: int = 10,
    grader_min_rrf: float | None = None,
    grader_min_rerank_score: float | None = None,
    tag_ids: Sequence[uuid.UUID] | None = None,
    channel_tag_id: uuid.UUID | None = None,
    channel_key: str | None = None,
    created_by: uuid.UUID | None = None,
    embedder: Embedder | None = None,
    rerank: bool = False,
    rerank_budget_ms: int | None = None,
    humus: bool | None = None,
    humus_kinds: frozenset[str] | None = None,
    exclude_humus_from_base: bool = False,
    graph: bool | None = None,
    graph_written_references: bool | None = None,
    probe: bool = False,
    include_deleted_sources: bool = False,
    exact_only: bool = False,
) -> tuple[list[Hit], RetrievalMeta]:
    """Like :func:`retrieve` but also returns a :class:`RetrievalMeta` so the
    caller can distinguish 'nothing relevant' from 'dense recall silently
    collapsed to keyword-only' (task 4f3c2207). ``retrieve`` is the thin
    hits-only wrapper over this.

    ``probe`` marks measurement traffic (the eval harness): a probe run
    is never recorded in ``retrieval_trace`` (Fase 0, task 561c6aca), so
    eval sweeps cannot forge the search demand the graph aggregation
    reads. Everything else about the pipeline is identical.

    Humus knobs (the empirical-gate levers, task 4836a6cc; all default to the
    historical behaviour so an untouched caller is byte-identical):
    ``humus`` None -> ``settings.humus_enabled`` (default True); an explicit
    bool overrides per-call (like ``rerank``). ``humus_kinds`` restricts the
    humus BRANCH to given ``humus_kind`` values (None = all) -- branch
    attribution only, the atoms stay retrievable via the base branches. When
    ``exclude_humus_from_base`` the humus-atom blobs are removed from EVERY
    branch (Config C: atoms as if never written), used to prove a
    consolidation query is answered by no raw blob; it implies the humus
    branch off (the two knobs are mutually exclusive -- a branch over an
    excluded set could only be empty).

    ``graph_written_references`` lets the graph walk read written references
    as edges for this call (None = ``settings.graph_written_references_
    enabled``); it is the lever of the ADR-0073 retrieval A/B and only acts
    when the graph stage runs.

    ``rerank_budget_ms`` is how long this call lets the cross-encoder run
    (None = ``settings.reranker_budget_ms``), clamped to
    ``settings.reranker_budget_max_ms``. What the rerank actually did comes
    back in ``meta.rerank``."""
    await require_role(session, org_id, actor_id, Role.member)
    channel_id = await _resolve_channel_tag_id(
        session, org_id=org_id, channel_tag_id=channel_tag_id, channel_key=channel_key
    )
    from mycelium_core.services.embedder_resolver import resolve_hosted_embedder

    emb = embedder or get_embedder()
    # ``exact_only``: verbatim matching, nothing else. An entity-code lookup
    # (see ``lookup.looks_like_entity_code``) has no similarity question to
    # ask, so the query is never embedded -- no dense branch, no humus, no
    # cross-encoder, and no embed cost metered for a query that could only
    # have returned its arbitrary nearest neighbours.
    qres = None if exact_only else await _safe_embed(emb, query, side=EmbedSide.query)
    if qres is not None:
        # The query embedding is also a metered cost op. Skipped when
        # the embedder is unavailable: there is no semantic branch and
        # thus no embedding cost (keyword-only retrieval).
        await billing.meter_if_billable(
            session,
            org_id=org_id,
            actor_id=actor_id,
            operation_id=operation_id,
            op="embed_query",
            model_id=qres.model_id,
            units_in=Decimal(qres.tokens),
            basis=CostBasis.local,
        )
    # Optional hosted query embed for the dual-tier fused read: when the
    # org has a hosted embedder we embed the query with it too so
    # SemanticDenseStage hits both tiers in one pass. Metered on the
    # org's basis (our_key/byok), not local.
    hosted = await resolve_hosted_embedder(session, org_id)
    hosted_emb = hosted[0] if hosted is not None else None
    hosted_basis = hosted[1] if hosted is not None else CostBasis.local
    qres_hosted = (
        await _safe_embed(hosted_emb, query, side=EmbedSide.query)
        if hosted_emb is not None and not exact_only
        else None
    )
    if qres_hosted is not None:
        await billing.meter_if_billable(
            session,
            org_id=org_id,
            actor_id=actor_id,
            operation_id=operation_id,
            op="embed_query_hosted",
            model_id=qres_hosted.model_id,
            units_in=Decimal(qres_hosted.tokens),
            basis=hosted_basis,
        )

    # Build the per-call context (predicates pre-computed once) and run
    # the canonical retrieval pipeline. The pipeline is the extension
    # point: rerankers / HyDE / chunking-dedupe land as additional
    # stages without touching this function.
    from mycelium_core.config import get_settings as _get_settings
    from mycelium_core.services.retrieval import RetrievalContext, RetrievalPipeline
    from mycelium_core.services.retrieval.stages import (
        AccessCounterStage,
        CrossEncoderRerankerStage,
        DedupeBySourceStage,
        GraderMinStage,
        GraphGate,
        GraphProximityStage,
        HumusCapStage,
        HumusStage,
        LexicalFTSStage,
        LimitStage,
        OrderingStage,
        RelativeFloorStage,
        RerankGate,
        RetrievalTraceStage,
        RRFFusionStage,
        SemanticDenseStage,
        humus_note_blob_exclusion,
        ineffective_source_blob_exclusion,
    )

    pred = _project_pred(project_id)
    # Tags are a facet *inside* the perimeter, never a way past it: ANDed
    # into both branches, never replacing the perimeter predicate (which
    # itself reads the project tag of a NULL-perimeter blob, ADR-0114). A
    # blob must carry every requested tag (faceted AND).
    # The optional memory channel is just one more required tag (it does
    # not get a special SQL path; it folds into the AND set).
    wanted = set(tag_ids or ())
    if channel_id is not None:
        wanted.add(channel_id)
    # The effective-source gate, folded into every retrieval stage at once
    # (the lexical/semantic stages fold ``tag_clauses`` into their WHERE, and
    # the humus stage inherits this base context): ADR-0043 D2 withholds
    # autonomously-generated, not-yet-approved notes (``review_state=
    # 'proposed'``), and task c5da112c withholds SOFT-DELETED sources -- a
    # trashed note/task must not keep surfacing through its index blobs
    # (restore brings them back with no re-index; hard deletion instead
    # erases the blobs by provenance, see ``erase_blobs_for_sources``).
    # ``include_deleted_sources`` is the unified /search "show the bin"
    # opt-in: it lifts only the soft-delete legs, never the proposed one.
    # Unconditional + a no-op when every source is effective.
    tag_clauses: tuple[ColumnElement[bool], ...] = (
        ineffective_source_blob_exclusion(org_id, include_deleted=include_deleted_sources),
    )
    # Config C of the humus A/B (task 4836a6cc): remove humus-atom blobs from
    # every branch (lexical/dense inherit tag_clauses, and the humus branch's
    # own predicate AND-ed with this NOT IN yields empty), so the pipeline
    # behaves as if the atoms were never written.
    if exclude_humus_from_base:
        tag_clauses = (*tag_clauses, humus_note_blob_exclusion(org_id))
    if wanted:
        tagged = (
            select(MemoryBlobTag.blob_id)
            .where(
                MemoryBlobTag.org_id == org_id,
                MemoryBlobTag.tag_id.in_(wanted),
            )
            .group_by(MemoryBlobTag.blob_id)
            .having(func.count(func.distinct(MemoryBlobTag.tag_id)) == len(wanted))
        )
        tag_clauses = (*tag_clauses, MemoryBlob.id.in_(tagged))
        # The agent memory lane recalls free memories only (``is_free_memory``):
        # a note part, task, or comment index blob is never an agent memory
        # regardless of what tags it carries.
        if await _wants_agent_channel(session, wanted):
            tag_clauses = (*tag_clauses, is_free_memory())
    if created_by is not None:
        # Provenance-filtered recall (migration 0085): fold the author predicate
        # into every stage's WHERE like the tag facets, so "recall only what
        # identity X wrote" holds across the lexical and semantic branches. A
        # first-class column filter, not the tag-lane convention it supersedes.
        tag_clauses = (*tag_clauses, MemoryBlob.created_by == created_by)

    ctx = RetrievalContext(
        session=session,
        org_id=org_id,
        actor_id=actor_id,
        project_id=project_id,
        operation_id=operation_id,
        embedder=emb,
        project_pred=pred,
        tag_clauses=tag_clauses,
        query_embedding=qres,
        extras={"query_embedding_hosted": qres_hosted} if qres_hosted is not None else {},
    )
    # Reranker stage is added between RRF and the final ordering only
    # when the caller asked for it (``rerank=True``) OR the workspace
    # has it enabled globally. The stage itself further gates on
    # query length and candidate count (see RerankGate); a gated-off
    # stage is a no-op so the pipeline cost is bounded by RRF.
    settings = _get_settings()
    use_rerank = (rerank or settings.reranker_enabled) and not exact_only
    # Humus branch on/off: an explicit ``humus=`` wins; else the workspace
    # default (``settings.humus_enabled``, historically True). When off, both
    # the humus source stage and its cap are dropped from the pipeline.
    # ``exclude_humus_from_base`` forces the branch off: the branch predicate
    # ANDs the base tag_clauses (which then contain the exclusion), so a
    # branch over an excluded set could only run empty -- short-circuit it.
    use_humus = settings.humus_enabled if humus is None else humus
    if exclude_humus_from_base or exact_only:
        # Humus is a dense branch; there is nothing for it to do without a
        # query embedding.
        use_humus = False
    # Fase 4 graph-proximity source on/off (task 561c6aca): an explicit
    # ``graph=`` wins, else the workspace default (dark). Its seeds are the
    # first pass's own hits, so it is mounted after fusion; byte-identical to
    # today when off. An exact-code lookup never walks: that path is answering
    # "this id", and a neighbourhood is the opposite of an exact answer.
    use_graph = (settings.graph_stage_enabled if graph is None else graph) and not exact_only
    sem_min_sim = await semantic_min_similarity(session, org_id)
    # The grader/abstain floor: an explicit caller value wins; otherwise
    # fall back to the per-org setting (WS-B1). Resolving it here means
    # every surface -- /search, MCP search, memory retrieve -- abstains
    # consistently without exposing a per-call knob.
    effective_grader_min = grader_min_rrf
    if effective_grader_min is None:
        effective_grader_min = await grader_min_rrf_floor(session, org_id)
    # The reranker quality floor (task f0d24fdb): an explicit caller
    # value wins, else the per-org setting. Only bites when the reranker ran
    # (GraderMinStage); resolving it here keeps every surface consistent.
    effective_grader_min_rerank = grader_min_rerank_score
    if effective_grader_min_rerank is None:
        effective_grader_min_rerank = await grader_min_rerank_score_floor(session, org_id)
    from mycelium_core.services.retrieval.types import Stage as _Stage

    stages: list[_Stage] = [LexicalFTSStage(oversample=_OVERSAMPLE, exact_only=exact_only)]
    if not exact_only:
        stages.append(SemanticDenseStage(oversample=_OVERSAMPLE, min_similarity=sem_min_sim))
    if use_humus:
        # Parallel humus source (ADR-0034): archived material re-enters the
        # focused walk, late-fused below with a fixed boost + small k, then
        # hard-capped (HumusCapStage) so it never crowds out live notes.
        stages.append(
            HumusStage(oversample=_OVERSAMPLE, min_similarity=sem_min_sim, kinds=humus_kinds)
        )
    stages.append(
        RRFFusionStage(
            k=_RRF_K,
            weights={
                "lexical_exact": _LEXICAL_EXACT_WEIGHT,
                "lexical_stem": _LEXICAL_STEM_WEIGHT,
                "semantic": _SEMANTIC_RRF_WEIGHT,
                "semantic_hosted": _SEMANTIC_RRF_WEIGHT,
                # Harmless when the humus branch is off (no candidate carries a
                # ``humus`` stage score, so the weight applies to nothing).
                "humus": _HUMUS_RRF_BOOST,
                # Fase 4: the graph source folds its own rank into the fused
                # score post-fusion (GraphProximityStage), so this entry is
                # documentation parity rather than arithmetic. Harmless when
                # the stage is off: no candidate carries a ``graph`` score.
                "graph": _GRAPH_RRF_WEIGHT,
            },
        )
    )
    if use_graph:
        # Fase 4 (task 561c6aca): seed the bounded neighbourhood walk from the
        # top fused hits and fold graph-reachable notes in as an extra RRF
        # branch. Mounted AFTER fusion (the seeds need the first pass) and
        # BEFORE the reranker, so an injected candidate is reranked and graded
        # like any other. Size-independent (Fase 1).
        stages.append(
            GraphProximityStage(
                k=_RRF_K,
                weight=_GRAPH_RRF_WEIGHT,
                seeds=settings.graph_stage_seeds,
                node_budget=settings.graph_stage_node_budget,
                gate=GraphGate(
                    min_query_tokens=settings.graph_min_query_tokens,
                    min_candidates=settings.graph_min_candidates,
                ),
                written_references=graph_written_references,
            )
        )
    if use_rerank:
        stages.append(
            CrossEncoderRerankerStage(
                budget_s=resolve_rerank_budget_ms(rerank_budget_ms) / 1000.0,
                max_pairs=settings.reranker_max_pairs,
                gate=RerankGate(
                    min_query_tokens=settings.reranker_min_query_tokens,
                    min_candidates=settings.reranker_min_candidates,
                ),
            )
        )
    stages.extend(
        [
            OrderingStage(),
            # DedupeBySourceStage runs after ordering so the candidate
            # kept per source is the highest-scored chunk (the order is
            # already RRF/rerank-DESC by this point). It also runs
            # BEFORE Limit so the truncation is on unique sources, not
            # on chunks (otherwise top-10 could collapse to 3 sources
            # with 7 chunks of the same parent).
            DedupeBySourceStage(),
            # Cut the weighted-down semantic tail once the real (lexical)
            # hits have set the top score. No-op for flat all-semantic
            # (conceptual) queries, so recall there is unchanged.
            RelativeFloorStage(ratio=_RELATIVE_FLOOR_RATIO),
            GraderMinStage(
                min_score=effective_grader_min,
                min_rerank_score=effective_grader_min_rerank,
            ),
        ]
    )
    if use_humus:
        # Hard cap on humus slots (ADR-0034): runs after ordering so the
        # kept humus are the most relevant; freed slots fall to live
        # candidates ranked just below, then LimitStage truncates.
        stages.append(HumusCapStage(ratio=_HUMUS_FOCUSED_CAP, limit=limit))
    stages.extend(
        [
            LimitStage(k=limit),
            AccessCounterStage(),
        ]
    )
    # Fase 0 (task 561c6aca): trace the served top-m for the offline
    # edge-usage aggregation. Mounted last so it records exactly what
    # the caller gets; never mounted for probe (eval) traffic so
    # measurement runs don't forge search demand.
    if settings.retrieval_trace_enabled and not probe:
        stages.append(RetrievalTraceStage())
    pipeline = RetrievalPipeline(stages=stages)
    top = await pipeline.run(query, ctx)

    def _meta(hits: list[Hit]) -> RetrievalMeta:
        # The semantic stage records its diagnostics into ctx.extras (the
        # designated per-call scratch slot); read them back here.
        diag = ctx.extras.get("semantic_diag") or {}
        abstained = bool(ctx.extras.get("grader_abstained"))
        # The stage records WHICH floor fired (rrf vs rerank score); fall back
        # to the RRF reason for the legacy path that didn't set it.
        reason = ctx.extras.get("grader_abstain_reason") or "grader_min_rrf"
        graph_diag = ctx.extras.get("graph_diag") or {}
        return RetrievalMeta(
            query_embedded=qres is not None or qres_hosted is not None,
            dense_branch_contributed=bool(diag.get("contributed", False)),
            dense_rejected_by_floor=int(diag.get("floor_rejected", 0)),
            keyword_only_hits=sum(
                1 for h in hits if (h.blob.model_id or _KEYWORD_ONLY_MODEL) == _KEYWORD_ONLY_MODEL
            ),
            embedding_truncated_hits=sum(
                1
                for h in hits
                # A row with no vector has nothing to truncate; it is
                # already declared by keyword_only_hits above.
                if h.blob.embedding is not None
                and embedding_covers_head_only(h.blob.text, window=settings.embedder_max_seq_tokens)
            ),
            abstained=abstained,
            abstain_reason=reason if abstained else None,
            rerank=ctx.extras.get("rerank"),
            graph_ran=bool(graph_diag.get("ran", False)),
            graph_contributed=int(graph_diag.get("contributed", 0)),
        )

    if not top:
        # Empty is exactly the case the meta exists for: an empty result with
        # query_embedded=False (or dense_rejected_by_floor>0) means 'recall
        # was degraded', not 'nothing relevant'.
        return [], _meta([])
    # Load full blobs for the result (the pipeline carries only ids +
    # rank; the caller still expects ``Hit(blob=MemoryBlob, rrf=score)``).
    blobs = {
        b.id: b
        for b in (
            await session.execute(
                select(MemoryBlob).where(MemoryBlob.id.in_([c.blob_id for c in top]))
            )
        )
        .scalars()
        .all()
    }
    # Multi-chunk detection + targeted ts_headline (task d46833bb): a
    # source is "multi-chunk" when its BlobSource rows count > 1. For
    # those, run a single batched ts_headline over the WINNING chunk
    # text (blob.text already holds the chunk after ParagraphChunker)
    # so the SPA can render a snippet from the right paragraph. Whole-
    # doc / single-vector blobs skip the SQL entirely.
    multi_chunk_sources = await _multi_chunk_source_ids(
        session, sources=[(c.source_kind, c.source_id) for c in top]
    )
    snippet_blob_ids = [
        c.blob_id
        for c in top
        if c.blob_id in blobs and (c.source_kind, c.source_id) in multi_chunk_sources
    ]
    snippets = await _ts_headlines(session, blob_ids=snippet_blob_ids, query=query)
    hits = [
        Hit(
            blob=blobs[c.blob_id],
            rrf=c.score,
            chunk_index=c.chunk_index,
            chunk_snippet=snippets.get(c.blob_id),
            provenance=c.provenance,
            scores_by_stage=dict(c.scores_by_stage),
        )
        for c in top
        if c.blob_id in blobs
    ]
    return hits, _meta(hits)


async def retrieve(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: ProjectScope,
    query: str,
    operation_id: str,
    limit: int = 10,
    grader_min_rrf: float | None = None,
    grader_min_rerank_score: float | None = None,
    tag_ids: Sequence[uuid.UUID] | None = None,
    channel_tag_id: uuid.UUID | None = None,
    channel_key: str | None = None,
    created_by: uuid.UUID | None = None,
    embedder: Embedder | None = None,
    rerank: bool = False,
    humus: bool | None = None,
    humus_kinds: frozenset[str] | None = None,
    exclude_humus_from_base: bool = False,
    probe: bool = False,
    include_deleted_sources: bool = False,
) -> list[Hit]:
    """Hybrid RRF retrieval -> the ranked hits. Thin wrapper over
    :func:`retrieve_with_meta` for the callers that don't need the recall
    diagnostics (the majority); the meta variant powers the MCP search
    tools. See :func:`retrieve_with_meta` for the humus knobs."""
    hits, _meta = await retrieve_with_meta(
        session,
        org_id=org_id,
        actor_id=actor_id,
        project_id=project_id,
        query=query,
        operation_id=operation_id,
        limit=limit,
        grader_min_rrf=grader_min_rrf,
        grader_min_rerank_score=grader_min_rerank_score,
        tag_ids=tag_ids,
        channel_tag_id=channel_tag_id,
        channel_key=channel_key,
        created_by=created_by,
        embedder=embedder,
        rerank=rerank,
        humus=humus,
        humus_kinds=humus_kinds,
        exclude_humus_from_base=exclude_humus_from_base,
        probe=probe,
        include_deleted_sources=include_deleted_sources,
    )
    return hits


async def _multi_chunk_source_ids(
    session: AsyncSession,
    *,
    sources: list[tuple[str | None, str | None]],
) -> set[tuple[str, str]]:
    """Return the set of ``(source_kind, source_id)`` that have more than
    one BlobSource row (i.e. were paragraph-split). One batched SELECT.
    ``None`` entries are dropped silently (legacy blobs without
    provenance)."""
    valid: list[tuple[str, str]] = [(k, s) for (k, s) in sources if k is not None and s is not None]
    if not valid:
        return set()

    # Postgres tuple-IN works via ROW(...) IN (VALUES (...), ...). Using
    # parametrized binds keeps it injection-safe and lets the planner
    # treat the value list as a small constant.
    placeholders = ", ".join(f"(:k{i}, :s{i})" for i in range(len(valid)))
    params: dict[str, str] = {}
    for i, (k, s) in enumerate(valid):
        params[f"k{i}"] = k
        params[f"s{i}"] = s
    sql = sa_text(
        f"SELECT source_kind, source_id"  # noqa: S608 (placeholders are generated bind-param names)
        f"  FROM blob_sources"
        f" WHERE (source_kind, source_id) IN ({placeholders})"
        f" GROUP BY source_kind, source_id"
        f" HAVING COUNT(*) > 1"
    )
    rows = (await session.execute(sql, params)).all()
    return {(row.source_kind, row.source_id) for row in rows}


async def _ts_headlines(
    session: AsyncSession, *, blob_ids: list[uuid.UUID], query: str
) -> dict[uuid.UUID, str]:
    """Postgres-native snippet over ``memory_blobs.text``. Mirrors the
    helper in ``task_search`` so each service stays self-contained.
    Highlights in the row's OWN language (task b1baaf52) so a stemmed hit
    is actually emphasised (it: fatture->fattura), MaxFragments=1 /
    MaxWords=20 to fit the SPA inline preview."""
    if not blob_ids:
        return {}

    sql = sa_text(
        "SELECT id, ts_headline(fts_language::regconfig, text,"
        " plainto_tsquery(fts_language::regconfig, :q),"
        " 'MaxFragments=1, MaxWords=20') AS snippet"
        " FROM memory_blobs"
        " WHERE id = ANY(:ids)"
    )
    rows = (await session.execute(sql, {"q": query, "ids": blob_ids})).all()
    return {row.id: row.snippet for row in rows}


async def erase_blobs_for_sources(
    session: AsyncSession,
    *,
    sources: Sequence[tuple[str, str]],
) -> int:
    """Bulk provenance erase: drop the ``blob_sources`` rows for every
    ``(source_kind, source_id)`` pair, then delete any blob left with no
    provenance at all. Returns the number of blobs deleted.

    The shared primitive behind :func:`gdpr_erase` AND the SOVEREIGN
    hard-delete path (``trash.empty_trash``, task c5da112c). Rationale:
    the index blobs are cleaned by ORM/mapper listeners on the ORM
    paths, but a bulk ``DELETE`` bypasses them -- without this call a
    hard-deleted note/task would leave its full-text blobs orphaned AND
    retrievable forever. Erasing by provenance mirrors ``gdpr_erase``:
    a derived memory whose ONLY provenance was a purged source dies with
    it. That is deliberate for the sovereign paths (a human explicitly
    destroying data) and exactly why the AUTONOMOUS retention sweep does
    NOT use whole-entity pairs (see ``entity_revisions.
    hard_delete_soft_deleted``: §12, the timer must not destroy
    independent memories that merely cite a purged row). Internal
    primitive: no RBAC and no audit here -- callers gate and log. RLS
    scopes every statement to the tenant. Statements are chunked so a
    large trash purge cannot exceed the driver's bind-parameter cap."""
    pairs = sorted({(k, s) for k, s in sources})
    if not pairs:
        return 0
    affected: set[uuid.UUID] = set()
    for i in range(0, len(pairs), _ERASE_CHUNK):
        chunk = pairs[i : i + _ERASE_CHUNK]
        pair_cond = tuple_(BlobSource.source_kind, BlobSource.source_id).in_(chunk)
        affected.update(
            (await session.execute(select(BlobSource.blob_id).where(pair_cond))).scalars().all()
        )
        await session.execute(delete(BlobSource).where(pair_cond))
    if not affected:
        return 0
    await session.flush()
    deleted = 0
    affected_ids = sorted(affected, key=str)
    for i in range(0, len(affected_ids), _ERASE_CHUNK):
        chunk_ids = affected_ids[i : i + _ERASE_CHUNK]
        orphaned = (
            (
                await session.execute(
                    select(MemoryBlob.id).where(
                        MemoryBlob.id.in_(chunk_ids),
                        ~select(BlobSource.blob_id)
                        .where(BlobSource.blob_id == MemoryBlob.id)
                        .exists(),
                    )
                )
            )
            .scalars()
            .all()
        )
        if orphaned:
            await session.execute(delete(MemoryBlob).where(MemoryBlob.id.in_(orphaned)))
            deleted += len(orphaned)
    await session.flush()
    return deleted


async def erase_blobs_citing(
    session: AsyncSession,
    *,
    sources: Sequence[tuple[str, str]],
) -> list[uuid.UUID]:
    """Delete every blob that names any of these ``(source_kind, source_id)``
    pairs among its provenance, whatever else it names. Returns their ids.

    The erasure of a note (docs/adr/0106) and not the other deletes: a blob
    citing an erased note was written from it, and a second source does not
    make the erased text any less present in it (a consolidated concept
    carries its members' text; an agent's memory citing two notes carries
    both). :func:`erase_blobs_for_sources` keeps such a blob, which is right
    for a person emptying the bin and wrong for an erasure. Internal
    primitive: no RBAC and no audit. The caller runs it outside the
    request's project perimeter (``db.index_maintenance_scope``), since a
    blob takes the project of what it was written from."""
    pairs = sorted({(k, s) for k, s in sources})
    if not pairs:
        return []
    citing: set[uuid.UUID] = set()
    for i in range(0, len(pairs), _ERASE_CHUNK):
        chunk = pairs[i : i + _ERASE_CHUNK]
        citing.update(
            (
                await session.execute(
                    select(BlobSource.blob_id).where(
                        tuple_(BlobSource.source_kind, BlobSource.source_id).in_(chunk)
                    )
                )
            )
            .scalars()
            .all()
        )
    ids = sorted(citing, key=str)
    for i in range(0, len(ids), _ERASE_CHUNK):
        await session.execute(
            delete(MemoryBlob).where(MemoryBlob.id.in_(ids[i : i + _ERASE_CHUNK]))
        )
    await session.flush()
    return ids


async def gdpr_erase(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    source_kind: str,
    source_id: str,
) -> int:
    """Remove the provenance link; delete any blob left with no
    provenance (cascading its embedding/sources/cluster membership)."""
    await require_role(session, org_id, actor_id, Role.member)
    deleted = await erase_blobs_for_sources(session, sources=[(source_kind, source_id)])
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="memory_blob",
        entity_id=None,
        action="gdpr_erase",
        diff={"source": f"{source_kind}:{source_id}", "deleted": str(deleted)},
    )
    return deleted


async def recompute_tier(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    half_life_days: float = 30.0,
    hot_threshold: float = 5.0,
    warm_threshold: float = 1.0,
    now: dt.datetime | None = None,
) -> dict[str, int]:
    """Deterministic tier from a decayed access score + importance.
    Never deletes: a rare blob is demoted to cold, still queryable
    (ADR-0016 invariant)."""
    ref = now or dt.datetime.now(tz=dt.UTC)
    blobs = list(
        (await session.execute(select(MemoryBlob).where(MemoryBlob.org_id == org_id)))
        .scalars()
        .all()
    )
    counts = {"hot": 0, "warm": 0, "cold": 0}
    for b in blobs:
        age_days = 0.0
        if b.last_accessed_at is not None:
            age_days = (ref - b.last_accessed_at).total_seconds() / 86400.0
        decay = 0.5 ** (age_days / half_life_days)
        score = float(b.importance) + float(b.access_count) * decay
        tier = "hot" if score >= hot_threshold else "warm" if score >= warm_threshold else "cold"
        b.tier = tier
        b.access_score = Decimal(str(round(score, 6)))
        counts[tier] += 1
    await session.flush()
    return counts


async def consolidate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID | None,
    blob_ids: Sequence[uuid.UUID],
    embedder: Embedder | None = None,
    operation_id: str,
) -> MemoryBlob:
    """Deterministically merge same-(org, project) blobs into one
    concept, preserving every source's provenance. Never crosses
    org/project: blobs of different projects are refused. LLM summarization is an optional later
    refinement; v1 concatenates deterministically."""
    await require_role(session, org_id, actor_id, Role.member)
    members = list(
        (await session.execute(select(MemoryBlob).where(MemoryBlob.id.in_(list(blob_ids)))))
        .scalars()
        .all()
    )
    if not members:
        raise NotFoundError(MessageCode.MEMORY_NOT_FOUND)
    for m in members:
        if m.org_id != org_id or m.project_id != project_id:
            raise DomainError(MessageCode.MEMORY_CROSS_SUBJECT)
    # The project of a NULL-perimeter member is its project tag (ADR-0114):
    # two such members tagged with two projects are two subjects, and the
    # concept, which takes the union of their tags, would name both.
    project_tags = (
        await session.execute(
            select(MemoryBlobTag.blob_id, MemoryBlobTag.tag_id).where(
                MemoryBlobTag.blob_id.in_([m.id for m in members]),
                MemoryBlobTag.tag_kind == TagKind.project,
            )
        )
    ).all()
    tag_of = {blob_id: tag_id for blob_id, tag_id in project_tags}
    if len({tag_of.get(m.id) for m in members}) > 1:
        raise DomainError(MessageCode.MEMORY_CROSS_SUBJECT)
    cluster_id = uuid.uuid4()
    merged_text = "\n\n".join(sorted((m.text or "") for m in members))
    await _hold_what_members_cite(session, member_ids=[m.id for m in members])
    consolidated = await write_blob(
        session,
        org_id=org_id,
        actor_id=actor_id,
        project_id=project_id,
        text_body=merged_text,
        operation_id=operation_id,
        namespace="consolidated",
        embedder=embedder,
    )
    consolidated.cluster_id = cluster_id
    member_ids = [m.id for m in members]
    await session.execute(
        update(MemoryBlob).where(MemoryBlob.id.in_(member_ids)).values(cluster_id=cluster_id)
    )
    # Preserve provenance: copy every member source onto the concept, with
    # what the notes they cite came from (a member written before its notes'
    # origins were cited, docs/adr/0106).
    src_rows = (
        await session.execute(
            select(BlobSource.source_kind, BlobSource.source_id)
            .where(BlobSource.blob_id.in_(member_ids))
            .distinct()
        )
    ).tuples()
    for kind, sid in await note_lineage.cited_with_origins(session, sorted(src_rows)):
        session.add(
            BlobSource(
                blob_id=consolidated.id,
                org_id=org_id,
                source_kind=kind,
                source_id=sid,
            )
        )
    await session.flush()
    # The concept inherits the union of its members' tags (same spirit
    # as the provenance union above; deterministic, never cross-subject
    # since all members share (org, project)).
    member_tags = set(
        (
            await session.execute(
                select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id.in_(member_ids)).distinct()
            )
        )
        .scalars()
        .all()
    )
    await _attach_blob_tags(session, org_id=org_id, blob_id=consolidated.id, tag_ids=member_tags)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="memory_blob",
        entity_id=consolidated.id,
        action="consolidate",
        diff={"members": str(len(members))},
    )
    return consolidated


async def _hold_what_members_cite(
    session: AsyncSession, *, member_ids: Sequence[uuid.UUID]
) -> None:
    """Before a concept is written from its members' text: hold the notes
    and the email messages the members cite, then check the members are all
    still there.

    The erasure of a note (docs/adr/0106) locks the notes it erases, and
    turns the messages they were made from into tombstones, before it looks
    for the blobs citing them. So either this holds first, and the erasure
    waits for the commit and finds the concept by the provenance it copies
    from its members; or the erasure holds first, and once it commits a
    member it deleted is missing here, and nothing is written from its text.
    Without it, the erasure deleted the members while the concept was being
    embedded, and the concept was written with their text and, the members
    gone, with no provenance to find it by."""
    cited = (
        await session.execute(
            select(BlobSource.source_kind, BlobSource.source_id).where(
                BlobSource.blob_id.in_(list(member_ids)),
                BlobSource.source_kind.in_(("note", "note_part", "email_message")),
            )
        )
    ).all()
    by_kind: dict[str, set[uuid.UUID]] = {"note": set(), "note_part": set(), "email_message": set()}
    for kind, raw in cited:
        try:
            by_kind[kind].add(uuid.UUID(raw))
        except ValueError:
            continue  # a provenance that names no row holds nothing to wait for
    note_ids = set(by_kind["note"])
    if by_kind["note_part"]:
        parts = list(by_kind["note_part"])
        note_ids.update(
            (await session.execute(select(NotePart.note_id).where(NotePart.id.in_(parts))))
            .scalars()
            .all()
        )
        note_ids.update(
            (
                await session.execute(
                    select(NotePartTrash.note_id).where(NotePartTrash.id.in_(parts))
                )
            )
            .scalars()
            .all()
        )
    if note_ids:
        # Their ancestors first, as every writer holds them (note_lineage).
        await note_lineage.hold_lineage(session, note_ids, require=False)
    if by_kind["email_message"]:
        await session.execute(
            select(EmailMessage.id)
            .where(EmailMessage.id.in_(sorted(by_kind["email_message"], key=str)))
            .order_by(EmailMessage.id)
            .with_for_update(read=True)
        )
    still = (
        await session.execute(
            select(func.count()).select_from(MemoryBlob).where(MemoryBlob.id.in_(list(member_ids)))
        )
    ).scalar_one()
    if still != len(set(member_ids)):
        raise NotFoundError(MessageCode.MEMORY_NOT_FOUND)


async def get_blob(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    blob_id: uuid.UUID,
    include_ineffective_sources: bool = False,
) -> MemoryBlob:
    """One memory entry by id, with the SAME effective-source perimeter
    ``retrieve`` applies (task a186c989).

    ``ineffective_source_blob_exclusion`` used to be folded into the
    retrieval branches only, so a blob id captured from an earlier search
    kept serving the indexed text of a note that has since gone to the bin
    or is awaiting review -- the by-id read was the way around the
    perimeter, which is the same shape of hole the note-part surfaces had.

    ``include_ineffective_sources`` is for the callers that must reach a
    blob regardless of what its source is doing now, namely ``delete_blob``:
    withholding a blob from reading must never mean it can no longer be
    thrown away.
    """
    stmt = select(MemoryBlob).where(MemoryBlob.id == blob_id)
    if not include_ineffective_sources:
        # Local import for the same reason ``retrieve`` does it: the stage
        # package imports back into this module.
        from mycelium_core.services.retrieval.stages import (
            ineffective_source_blob_exclusion,
        )

        stmt = stmt.where(ineffective_source_blob_exclusion(org_id))
    b = (await session.execute(stmt)).scalar_one_or_none()
    if b is None:
        raise NotFoundError(MessageCode.MEMORY_NOT_FOUND)
    return b


async def delete_blob(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    blob_id: uuid.UUID,
) -> None:
    """Hard-delete one memory entry and everything that hangs off it.

    The blob is loaded org-scoped (RLS already constrains ``select`` to
    the tenant; a foreign / unknown id is MEMORY_NOT_FOUND -- same guard
    as ``get_blob``, so cross-org isolation is preserved). Deleting the
    ``memory_blobs`` row cascades by FK ON DELETE CASCADE to its
    ``blob_sources`` and ``memory_blob_tags`` (same composite-FK cascade
    ``gdpr_erase`` relies on); the embedding vector and the generated
    ``fts`` column live on the blob row itself and go with it. This is
    the user deleting a single entry directly (distinct from
    ``gdpr_erase``, which removes a provenance link and only deletes a
    blob left with no provenance)."""
    await require_role(session, org_id, actor_id, Role.member)
    # A blob whose source is trashed or awaiting review is hidden from
    # reading, never from deletion (task a186c989).
    blob = await get_blob(session, org_id=org_id, blob_id=blob_id, include_ineffective_sources=True)
    await session.execute(
        delete(MemoryBlob).where(MemoryBlob.id == blob.id, MemoryBlob.org_id == org_id)
    )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="memory_blob",
        entity_id=blob_id,
        action="delete",
    )


async def rechunk_legacy_sources(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    source_kind: str = "note",
    batch_size: int = 50,
    dry_run: bool = False,
    operation_id: str | None = None,
) -> dict[str, int]:
    """Re-index legacy whole-doc sources through the paragraph chunker.

    Task 2149e753 (follow-up to bbc21aa1). At deploy time every note
    was indexed as a single vector (chunk_index=0). After the chunker
    landed only NEW writes are paragraph-split; the old long notes
    stay single-vector and so miss the precision gain. This admin
    path finds those sources, deletes their old blob, and re-writes
    the same text via ``write_blob`` -- which now picks
    ``ParagraphChunker`` for ``namespace='note'`` text above the
    threshold, fanning out one ``MemoryBlob`` per paragraph.

    A source is a *rechunk candidate* iff every BlobSource row for
    it has ``chunk_index=0`` (so it was never chunked) AND its blob
    text exceeds the chunker threshold (otherwise the chunker would
    still pick ``WholeChunker``, so re-indexing changes nothing).

    Idempotent (sources whose blobs are already chunked are skipped
    by the SELECT). Each source is rewritten in the same transaction
    that loaded it: the old row's tags / project / importance are
    preserved on the new chunk-blobs.

    ``dry_run=True`` returns the candidate count without touching any
    rows -- useful to scope a rollout. ``batch_size`` caps the work
    per call (default 50): if ``rechunked == batch_size`` the caller
    should re-invoke until it drops below.
    """
    from mycelium_core.services.chunker import (
        approx_tokens,
        get_chunk_threshold_tokens,
    )

    # No service-level role gate: the only caller is the admin endpoint
    # ``/memory/rechunk`` which already enforces ``tenant_admin_ctx``
    # (platform admin capability + active X-Admin-Mode elevation). The
    # session is still RLS-scoped to the tenant org, so the SELECT and
    # mutations below can only see the caller's workspace.

    # Find candidate (source_kind, source_id) groups: every BlobSource
    # row for the source has chunk_index = 0 (NOT yet chunked). The
    # HAVING bool_or trick keeps it to a single batched pass.
    cand_rows = (
        await session.execute(
            select(
                BlobSource.source_kind,
                BlobSource.source_id,
            )
            .where(BlobSource.source_kind == source_kind)
            .group_by(BlobSource.source_kind, BlobSource.source_id)
            .having(func.bool_and(BlobSource.chunk_index == 0))
        )
    ).all()

    scanned = 0
    rechunked = 0
    skipped_short = 0
    for kind, sid in cand_rows:
        # Cap the work per call so the endpoint stays bounded.
        if rechunked >= batch_size:
            break
        # Load the legacy blob behind this source (there is exactly
        # one when every chunk_index is 0; defensively pick the
        # first if multiple rows pointed at the same blob).
        bs_row = (
            (
                await session.execute(
                    select(BlobSource).where(
                        BlobSource.source_kind == kind,
                        BlobSource.source_id == sid,
                    )
                )
            )
            .scalars()
            .first()
        )
        if bs_row is None:
            continue
        blob = (
            await session.execute(select(MemoryBlob).where(MemoryBlob.id == bs_row.blob_id))
        ).scalar_one_or_none()
        if blob is None:
            continue
        scanned += 1
        # Skip blobs with no text (defensive; the model column is
        # NOT NULL but the type hint admits Optional).
        original_text = blob.text or ""
        if not original_text:
            continue
        # Skip blobs the chunker would still leave whole (paragraph
        # split is only useful above the threshold). Counted separately
        # so callers can see why the candidate list shrank.
        if approx_tokens(original_text) < get_chunk_threshold_tokens():
            skipped_short += 1
            continue
        if dry_run:
            rechunked += 1
            continue
        # Snapshot the row's per-source metadata before deletion.
        original_project_id = blob.project_id
        original_importance = blob.importance
        original_namespace = blob.namespace
        original_tag_ids = [
            row.tag_id
            for row in (
                await session.execute(
                    select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == blob.id)
                )
            ).all()
        ]
        # Cascade-delete the legacy blob (FK ON DELETE CASCADE clears
        # blob_sources + memory_blob_tags + embedding vector + fts).
        await session.execute(
            delete(MemoryBlob).where(MemoryBlob.id == blob.id, MemoryBlob.org_id == org_id)
        )
        await session.flush()
        # Re-write the same text. ``write_blob`` re-runs the chunker;
        # the new BlobSource rows reuse ``(kind, sid)`` so any external
        # cross-link to the source survives the rechunk.
        await write_blob(
            session,
            org_id=org_id,
            actor_id=actor_id,
            project_id=original_project_id,
            text_body=original_text,
            operation_id=operation_id or f"rechunk-{sid}",
            namespace=original_namespace,
            sources=[(kind, sid)],
            importance=original_importance,
            tag_ids=original_tag_ids,
        )
        rechunked += 1

    return {
        "scanned": scanned,
        "rechunked": rechunked,
        "skipped_short": skipped_short,
        "batch_size": batch_size,
    }


async def attach_blob_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    blob_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    """Curate memory by hand / by the AI: add an explicit tag to an
    existing blob. Idempotent (re-adding is a no-op)."""
    await require_role(session, org_id, actor_id, Role.member)
    await get_blob(session, org_id=org_id, blob_id=blob_id)
    if not await _visible_tag_ids(session, [tag_id]):
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    # The same rule write_blob applies, at the other door that writes a
    # blob's tags: a second project tag, or one naming another project than
    # the blob's scalar, would make the blob a member of two (ADR-0114).
    # Read under the blob's row lock, and the scalar read again under it:
    # what ``get_blob`` returned may be the session's copy, and a move or
    # another tagging committed since is what the check has to see.
    await lock_blobs_for_tagging(session, select(MemoryBlob.id).where(MemoryBlob.id == blob_id))
    scalar = (
        await session.execute(
            select(MemoryBlob.project_id)
            .where(MemoryBlob.id == blob_id, MemoryBlob.org_id == org_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    current = set(
        (
            await session.execute(
                select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == blob_id)
            )
        )
        .scalars()
        .all()
    )
    await _refuse_contradicting_project_tags(session, project_id=scalar, tag_ids=current | {tag_id})
    try:
        async with session.begin_nested():
            session.add(MemoryBlobTag(blob_id=blob_id, org_id=org_id, tag_id=tag_id))
            await session.flush()
    except IntegrityError:
        return
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="memory_blob",
        entity_id=blob_id,
        action="attach_tag",
    )


async def detach_blob_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    blob_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    await require_role(session, org_id, actor_id, Role.member)
    await session.execute(
        delete(MemoryBlobTag).where(
            MemoryBlobTag.blob_id == blob_id, MemoryBlobTag.tag_id == tag_id
        )
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="memory_blob",
        entity_id=blob_id,
        action="detach_tag",
    )
