"""The garden's operations (ADR-0068): the first domain on the registry.

Each function here used to exist twice, as a REST route body in
``mycelium_api.routers.garden`` and as an MCP tool body in
``mycelium_mcp.server``, and the two had drifted: the tool never read the
classification cache and dropped the caller's learned priors, the route
served link suggestions without titles, the tool listed candidates without
the project perimeter. One body now serves both surfaces.

Who may call what is unchanged: reads cost ``notes:read``, the event stream
``events:read``, writes ``notes:write``, and approving or rejecting
generated text stays a person's act (``HUMAN_ONLY``) unless an assistant
carries out a decision the person wrote down.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from sqlalchemy import select

from mycelium_core import text_window
from mycelium_core.config import get_settings
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.garden_health import GardenHealthDaily
from mycelium_core.models.note import Note
from mycelium_core.models.precomputed_suggestion import PrecomputedSuggestion
from mycelium_core.operations import Kind, OpCtx, Target, executor_identity, operation
from mycelium_core.operations.garden_views import (
    GardenAcceptRatioOut,
    GardenApplyIn,
    GardenApplyOut,
    GardenCandidateEdge,
    GardenCandidateNode,
    GardenCandidatesIn,
    GardenCandidatesOut,
    GardenClassifyIn,
    GardenClassifyOut,
    GardenClustersOut,
    GardenClusterSuggestionOut,
    GardenDaysIn,
    GardenDelegatedDecideIn,
    GardenDelegatedDecisionOut,
    GardenDelegatedRevertIn,
    GardenDelegationPolicyOut,
    GardenDelegationStatsOut,
    GardenEventOut,
    GardenEventsIn,
    GardenFeatureDeltaOut,
    GardenGraphEdge,
    GardenGraphOut,
    GardenHealthEventOut,
    GardenHealthMetricOut,
    GardenHealthOut,
    GardenHealthSnapshotOut,
    GardenLearningRollbackIn,
    GardenLearningRollbackOut,
    GardenLearningTelemetryOut,
    GardenLinkCandidateOut,
    GardenLinkSuggestion,
    GardenLinkSuggestionsIn,
    GardenLinkSuggestionsOut,
    GardenListIn,
    GardenMaturitySuggestionOut,
    GardenNoArgs,
    GardenProposalAcceptIn,
    GardenProposalAcceptOut,
    GardenProposalItem,
    GardenProposalQueueIn,
    GardenProposalQueueOut,
    GardenProposalRejectIn,
    GardenProposalRejectOut,
    GardenProposalShownIn,
    GardenProposalShownOut,
    GardenProposalSubmitIn,
    GardenProposalSubmitOut,
    GardenProposerPrecision,
    GardenProposerPrecisionOut,
    GardenReadingSetIn,
    GardenReadingStep,
    GardenReferenceChooseIn,
    GardenReferenceChooseOut,
    GardenRejectHotspotOut,
    GardenRestoreSourceIn,
    GardenRestoreSourceOut,
    GardenReviewActionIn,
    GardenReviewActionOut,
    GardenReviewCheckIn,
    GardenReviewCheckOut,
    GardenReviewDecisionIn,
    GardenReviewDecisionOut,
    GardenReviewFindingIn,
    GardenReviewForSourceItem,
    GardenReviewGuardedIn,
    GardenReviewNodeIn,
    GardenReviewPendingItem,
    GardenReviewReadIn,
    GardenReviewReadingOut,
    GardenReviewRejectedItem,
    GardenReviewRemoveOut,
    GardenReviewReviseIn,
    GardenReviewReviseOut,
    GardenReviewRevisionRef,
    GardenReviewSourceIn,
    GardenReviewSourceOut,
    GardenReviewSourceSliceOut,
    GardenTagSuggestionOut,
    GardenTelemetryIn,
    GardenWalkIn,
    GardenWalkOut,
    GardenWalkStep,
    GardenWrittenBacklink,
    GardenWrittenBacklinksIn,
    GardenWrittenBacklinksOut,
)
from mycelium_core.services import body_references as references_svc
from mycelium_core.services import candidates as candidates_svc
from mycelium_core.services import event_bus, focus_context, graph_local
from mycelium_core.services import garden_classify as classify_svc
from mycelium_core.services import garden_delegation as delegation_svc
from mycelium_core.services import garden_health as health_svc
from mycelium_core.services import garden_learning as learning_svc
from mycelium_core.services import garden_review as review_svc
from mycelium_core.services import graph as graph_svc
from mycelium_core.services import graph_snapshot as graph_snapshot_svc
from mycelium_core.services import link_prediction as linkpred_svc
from mycelium_core.services import link_proposals as proposals_svc

GARDEN = "garden"

# --------------------------------------------------------------------------
# Sensors
# --------------------------------------------------------------------------


def _snapshot_out(s: GardenHealthDaily) -> GardenHealthSnapshotOut:
    return GardenHealthSnapshotOut(
        day=s.day,
        metrics={k: GardenHealthMetricOut(**v) for k, v in s.metrics.items()},
    )


@operation(
    "garden.health",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenNoArgs,
    result=GardenHealthOut,
)
async def health(ctx: OpCtx, _p: GardenNoArgs) -> GardenHealthOut:
    """The garden's structural sensors (ADR-0035): the current readings and
    the last 30 daily snapshots, newest first. Values and floors, never a
    verdict."""
    live = await health_svc.compute_health(ctx.session, org_id=ctx.org_id)
    snaps = await health_svc.recent_snapshots(ctx.session, org_id=ctx.org_id, days=30)
    return GardenHealthOut(
        generated_at=datetime.datetime.now(datetime.UTC),
        metrics={k: GardenHealthMetricOut(**v) for k, v in live.as_dict().items()},
        trend=[_snapshot_out(s) for s in snaps],
    )


@operation(
    "garden.health.timeseries",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenDaysIn,
    result=list[GardenHealthSnapshotOut],
)
async def health_timeseries(ctx: OpCtx, p: GardenDaysIn) -> list[GardenHealthSnapshotOut]:
    """Daily sensor snapshots over the last ``days``, newest first. Reads the
    persisted snapshots only, no live recompute."""
    snaps = await health_svc.recent_snapshots(ctx.session, org_id=ctx.org_id, days=p.days)
    return [_snapshot_out(s) for s in snaps]


@operation(
    "garden.health.events",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenDaysIn,
    result=list[GardenHealthEventOut],
)
async def health_events(ctx: OpCtx, p: GardenDaysIn) -> list[GardenHealthEventOut]:
    """What changed (ADR-0035): the discrete events that plausibly explain a
    shift in the sensors, a classifier bump or a bulk edit, newest first."""
    events = await health_svc.recent_events(ctx.session, org_id=ctx.org_id, days=p.days)
    return [GardenHealthEventOut(at=e.at, kind=e.kind, detail=e.detail) for e in events]


@operation(
    "garden.events",
    domain=GARDEN,
    kind=Kind.READ,
    access="events:read",
    params=GardenEventsIn,
    result=list[GardenEventOut],
)
async def events(ctx: OpCtx, p: GardenEventsIn) -> list[GardenEventOut]:
    """The workspace coordination event stream (ADR-0036): the read, propose,
    commit, reject and snapshot events people and agents emit, newest first.
    There is no subscription: poll, passing the largest ``ts`` seen back as
    ``since``; a page of exactly ``limit`` rows may have more behind it."""
    since = p.since
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=datetime.UTC)
    if since is None and p.days is not None:
        since = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=p.days)
    rows = await event_bus.recent_events(ctx.session, org_id=ctx.org_id, limit=p.limit, since=since)
    return [
        GardenEventOut(
            id=e.id,
            actor_id=e.actor_id,
            actor_kind=e.actor_kind,
            kind=e.kind,
            node_kind=e.node_kind,
            node_id=e.node_id,
            parent_event_id=e.parent_event_id,
            payload=e.payload,
            ts=e.ts,
            applied_at=e.applied_at,
            applied_state=e.applied_state,
        )
        for e in rows
    ]


# --------------------------------------------------------------------------
# Structure
# --------------------------------------------------------------------------


@operation(
    "garden.graph",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenNoArgs,
    result=GardenGraphOut,
    only="rest",
    why=(
        "The whole workspace's edge list and centrality maps, which grow with the "
        "workspace, feed the mindmap renderer. An agent navigates the same graph "
        "with graph_walk and graph_focus_context."
    ),
)
async def graph(ctx: OpCtx, _p: GardenNoArgs) -> GardenGraphOut:
    """The workspace note graph in one answer: weighted undirected edges,
    PageRank centrality, live recency, and the betweenness of the last
    snapshot (``analytics_computed_at`` is its age; empty until the first)."""
    include_tasks = get_settings().garden_unified_task_graph_enabled
    edges = await graph_svc.compute_note_edge_weights(
        ctx.session, org_id=ctx.org_id, include_tasks=include_tasks
    )
    centrality = await graph_svc.compute_pagerank(
        ctx.session, org_id=ctx.org_id, include_tasks=include_tasks
    )
    recency = await graph_svc.compute_recency(ctx.session, org_id=ctx.org_id)
    snap = await graph_snapshot_svc.get_graph_snapshot(ctx.session, org_id=ctx.org_id)
    betweenness: dict[uuid.UUID, float] = {}
    if snap is not None:
        betweenness = {uuid.UUID(k): float(v) for k, v in snap.betweenness.items()}
    return GardenGraphOut(
        edges=[GardenGraphEdge(src=e.src, dst=e.dst, weight=e.weight) for e in edges],
        centrality=centrality,
        betweenness=betweenness,
        recency=recency,
        analytics_computed_at=snap.computed_at if snap is not None else None,
    )


@operation(
    "garden.clusters",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenNoArgs,
    result=GardenClustersOut,
)
async def clusters(ctx: OpCtx, _p: GardenNoArgs) -> GardenClustersOut:
    """Leiden communities over the weighted note graph: the community index
    of every note and the partition's modularity. An empty map and a null
    modularity when the clustering extra is not installed."""
    res = await graph_svc.compute_leiden_clusters(
        ctx.session,
        org_id=ctx.org_id,
        include_tasks=get_settings().garden_unified_task_graph_enabled,
    )
    return GardenClustersOut(
        clusters=res.clusters,
        modularity=res.modularity,
        count=len(set(res.clusters.values())),
    )


@operation(
    "garden.walk",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenWalkIn,
    result=GardenWalkOut,
    only="rest",
    why=(
        "A trajectory for the mindmap's pollinator animation, revisits included. "
        "An agent reads the same walks as a reading set with titles and snippets "
        "(garden.walk.reading_set)."
    ),
)
async def walk(ctx: OpCtx, p: GardenWalkIn) -> GardenWalkOut:
    """Three graph walks rooted at ``seed``: ``focused`` (personalised
    PageRank, top ``budget`` by mass), ``free_wander`` (a Node2Vec walk of
    length ``budget`` biased by ``p`` and ``q``), ``bounded`` (best-first,
    cost independent of the workspace size)."""
    seed = p.seed
    if p.mode == "bounded":
        hood = await graph_local.bounded_neighborhood(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            seed_note_id=seed,
            node_budget=p.budget,
        )
        humus_b = await graph_svc.humus_note_ids(ctx.session, org_id=ctx.org_id)
        return GardenWalkOut(
            seed=seed,
            mode=p.mode,
            steps=[
                GardenWalkStep(
                    note_id=n.note_id,
                    step=n.hop,
                    weight=n.weight,
                    provenance="humus" if n.note_id in humus_b else None,
                )
                for n in hood.nodes
            ],
        )
    if p.mode == "focused":
        ranks = await graph_svc.compute_personalized_pagerank(
            ctx.session, org_id=ctx.org_id, seed_ids=[seed]
        )
        ordered = sorted(
            ((nid, m) for nid, m in ranks.items() if nid != seed and m > 0),
            key=lambda kv: -kv[1],
        )[: p.budget]
        steps = [
            GardenWalkStep(note_id=nid, step=i + 1, weight=mass)
            for i, (nid, mass) in enumerate(ordered)
        ]
        return GardenWalkOut(seed=seed, mode=p.mode, steps=steps)
    path = await graph_svc.biased_random_walk(
        ctx.session,
        org_id=ctx.org_id,
        seed_id=seed,
        budget=p.budget,
        p=p.p,
        q=p.q,
        seed_rng=p.seed_rng,
    )
    humus = await graph_svc.humus_note_ids(ctx.session, org_id=ctx.org_id)
    steps = [
        GardenWalkStep(
            note_id=nid,
            step=i,
            weight=1.0 / max(1, i),
            provenance="humus" if nid in humus else None,
        )
        for i, nid in enumerate(path)
        if nid != seed or i == 0
    ]
    return GardenWalkOut(seed=seed, mode=p.mode, steps=steps)


@operation(
    "garden.walk.reading_set",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenReadingSetIn,
    result=list[GardenReadingStep],
    only="mcp",
    why=(
        "The SPA draws the trajectory (garden.walk). A reading set, each note "
        "once with its title and a snippet, is for a reader without the mindmap."
    ),
)
async def walk_reading_set(ctx: OpCtx, p: GardenReadingSetIn) -> list[GardenReadingStep]:
    """Traverse the note graph from ``seed`` and return the walked notes as a
    reading set: ``focused`` is the seed's personalised-PageRank
    neighbourhood, ``free_wander`` a Node2Vec walk that drifts across
    domains, ``bounded`` a best-first traversal whose cost does not grow
    with the workspace. Each step carries title, snippet and provenance, so
    you can move several hops without a lookup per note. For a reading set
    shaped by a query, use graph_focus_context. Read-only, no LLM."""
    steps = await focus_context.walk_context(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        seed_id=p.seed,
        mode=p.mode,
        budget=p.budget,
    )
    return [
        GardenReadingStep(
            note_id=w.note_id,
            step=w.step,
            weight=w.weight,
            title=w.title,
            snippet=w.snippet,
            provenance=w.provenance,
        )
        for w in steps
    ]


@operation(
    "garden.link_suggestions",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenLinkSuggestionsIn,
    result=GardenLinkSuggestionsOut,
)
async def link_suggestions(ctx: OpCtx, p: GardenLinkSuggestionsIn) -> GardenLinkSuggestionsOut:
    """The top ``k`` notes to link from ``note_id``: Adamic-Adar over shared
    tags mixed with personalised-PageRank mass, already-linked pairs
    excluded. Nothing is created: a person or an agent confirms a link with
    link_notes. Empty when there is no signal."""
    rows = await linkpred_svc.suggest_links_for_note(
        ctx.session, org_id=ctx.org_id, note_id=p.note_id, k=p.k
    )
    ids = [r.note_id for r in rows]
    titles: dict[uuid.UUID, str | None] = {}
    if ids:
        found = await ctx.session.execute(select(Note.id, Note.title).where(Note.id.in_(ids)))
        titles = {nid: title for nid, title in found.all()}
    return GardenLinkSuggestionsOut(
        source_note_id=p.note_id,
        suggestions=[
            GardenLinkSuggestion(
                note_id=r.note_id,
                title=titles.get(r.note_id),
                score=r.score,
                rationale=r.rationale,
                signals=r.signals,
            )
            for r in rows
        ],
    )


# --------------------------------------------------------------------------
# Proposals: classify and apply
# --------------------------------------------------------------------------


def _classify_from_live(res: classify_svc.ClassifyResult) -> GardenClassifyOut:
    return GardenClassifyOut(
        node_id=res.node_id,
        node_kind=res.node_kind,
        tags=[
            GardenTagSuggestionOut(tag_id=t.tag_id, confidence=t.confidence, rationale=t.rationale)
            for t in res.tags
        ],
        links=[
            GardenLinkCandidateOut(
                target_id=lc.target_id,
                link_kind=lc.link_kind,
                confidence=lc.confidence,
                rationale=lc.rationale,
            )
            for lc in res.links
        ],
        maturity=(
            GardenMaturitySuggestionOut(
                value=res.maturity.value,
                confidence=res.maturity.confidence,
                rationale=res.maturity.rationale,
                auto_apply=res.maturity.auto_apply,
            )
            if res.maturity is not None
            else None
        ),
        cluster=(
            GardenClusterSuggestionOut(
                leiden_id=res.cluster.leiden_id,
                modularity=res.cluster.modularity,
                confidence=res.cluster.confidence,
            )
            if res.cluster is not None
            else None
        ),
        signals_used=res.signals_used,
        model_version=res.model_version,
        generated_at=res.generated_at,
        source="live",
    )


def _classify_from_cache(
    node_id: uuid.UUID, rows: list[PrecomputedSuggestion], wanted: frozenset[str]
) -> GardenClassifyOut:
    """Rebuild the answer from the persisted suggestions (ADR-0042 D4/D6).
    The two display-only extras the cache does not keep (maturity
    ``auto_apply``, cluster ``modularity``) take a safe default; a
    ``refresh`` recomputes them."""
    tags: list[GardenTagSuggestionOut] = []
    links: list[GardenLinkCandidateOut] = []
    maturity: GardenMaturitySuggestionOut | None = None
    cluster: GardenClusterSuggestionOut | None = None
    for row in rows:
        v = row.suggestion_value
        if row.suggestion_type == "tag" and "tags" in wanted:
            tags.append(
                GardenTagSuggestionOut(
                    tag_id=uuid.UUID(str(v["tag_id"])),
                    confidence=row.confidence,
                    rationale=row.rationale or "",
                )
            )
        elif row.suggestion_type == "link" and "links" in wanted:
            links.append(
                GardenLinkCandidateOut(
                    target_id=uuid.UUID(str(v["target_id"])),
                    link_kind=str(v.get("link_kind", "related")),
                    confidence=row.confidence,
                    rationale=row.rationale or "",
                )
            )
        elif row.suggestion_type == "maturity" and "maturity" in wanted:
            maturity = GardenMaturitySuggestionOut(
                value=str(v["value"]),
                confidence=row.confidence,
                rationale=row.rationale or "",
                auto_apply=bool(v.get("auto_apply", False)),
            )
        elif row.suggestion_type == "cluster" and "cluster" in wanted:
            cluster = GardenClusterSuggestionOut(
                leiden_id=v.get("leiden_id"),
                modularity=v.get("modularity"),
                confidence=row.confidence,
            )
    return GardenClassifyOut(
        node_id=node_id,
        node_kind=rows[0].node_kind,
        tags=tags,
        links=links,
        maturity=maturity,
        cluster=cluster,
        signals_used=["precomputed"],
        model_version=classify_svc.MODEL_VERSION,
        generated_at=rows[0].computed_at,
        source="precomputed",
    )


@operation(
    "garden.classify",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenClassifyIn,
    result=GardenClassifyOut,
)
async def classify(ctx: OpCtx, p: GardenClassifyIn) -> GardenClassifyOut:
    """The proposal engine (ADR-0032, ADR-0042): tags, links, maturity and
    cluster proposed for a note (or a task, when the unified task graph is
    on), each with a confidence and a rationale, plus ``signals_used``.
    Read-only: act on a proposal with garden_apply. Serves the suggestions
    persisted at creation when they exist (``source = precomputed``) and
    recomputes otherwise or on ``refresh`` (``source = live``). Unknown
    ``kinds`` are dropped; an all-unknown set means all."""
    wanted: frozenset[str] | None = None
    if p.kinds is not None:
        requested = {k.strip() for k in p.kinds.split(",") if k.strip()}
        wanted = frozenset(requested & classify_svc.ALL_KINDS) or classify_svc.ALL_KINDS
    effective = wanted if wanted is not None else classify_svc.ALL_KINDS
    if not p.refresh:
        cached = await classify_svc.read_classification(
            ctx.session, org_id=ctx.org_id, node_id=p.node_id
        )
        if cached is not None:
            return _classify_from_cache(p.node_id, cached, effective)
    res = await classify_svc.classify_node(
        ctx.session, org_id=ctx.org_id, node_id=p.node_id, kinds=wanted, user_id=ctx.actor_id
    )
    return _classify_from_live(res)


@operation(
    "garden.apply",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenApplyIn,
    result=GardenApplyOut,
)
async def apply(ctx: OpCtx, p: GardenApplyIn) -> GardenApplyOut:
    """Apply or decline one garden_classify suggestion (ADR-0032, ADR-0037).
    ``accept`` and ``override`` perform the change through the ordinary
    idempotent services; ``reject`` and ``ignore`` change nothing. Every
    action records a classification_feedback event, the trail behind the
    learning loop and its rollback. ``auto`` is the worker's and is refused
    here, so a client cannot forge a system promotion."""
    feedback = await classify_svc.apply_suggestion(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        node_id=p.node_id,
        suggestion_type=p.suggestion_type,
        suggestion_value=p.suggestion_value,
        action=p.action,
        override_value=p.override_value,
        model_version=p.model_version or classify_svc.MODEL_VERSION,
        signals_snapshot=p.signals_snapshot,
    )
    return GardenApplyOut(
        feedback_id=feedback.id,
        node_id=p.node_id,
        suggestion_type=p.suggestion_type,
        action=p.action,
        applied=p.action in ("accept", "override"),
    )


@operation(
    "garden.candidates",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenCandidatesIn,
    result=GardenCandidatesOut,
)
async def candidates(ctx: OpCtx, p: GardenCandidatesIn) -> GardenCandidatesOut:
    """Is there distillation to do? Distillation is graph maintenance, so
    this returns two families, read-only and without an LLM call.

    NODE candidates compact inert material into a denser atom: ``distill``
    (one inert note), ``pattern`` (a Leiden cluster of archived notes),
    ``season`` (a quarter's archived notes). Act with distill_note,
    extract_cluster_pattern or synthesize_season.

    EDGE candidates curate the links: ``link_add`` (a strong pair with no
    link), ``link_prune`` (a related link whose basis has decayed),
    ``link_direct`` (search keeps crossing the pair one way; never applied
    automatically).

    Every atom produced from these waits in garden_review_pending until a
    person approves it."""
    result = await candidates_svc.list_distillation_candidates(
        ctx.session, org_id=ctx.org_id, project_id=ctx.project_id, kind=p.kind, limit=p.limit
    )
    return GardenCandidatesOut(
        nodes=[GardenCandidateNode(**n) for n in result["nodes"]],
        edges=[GardenCandidateEdge(**e) for e in result["edges"]],
    )


# --------------------------------------------------------------------------
# Review of generated text (ADR-0043)
# --------------------------------------------------------------------------


@operation(
    "garden.review.pending",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenListIn,
    result=list[GardenReviewPendingItem],
)
async def review_pending(ctx: OpCtx, p: GardenListIn) -> list[GardenReviewPendingItem]:
    """The review inbox (ADR-0043): generated notes awaiting a person's
    approval, newest first, each with the model that wrote it
    (``origin_model_id``) and the ``version`` to echo when acting on it."""
    pending = await review_svc.list_pending(ctx.session, org_id=ctx.org_id, limit=p.limit)
    return [
        GardenReviewPendingItem(
            note_id=x.note_id,
            title=x.title,
            humus_kind=x.humus_kind,
            origin_model_id=x.origin_model_id,
            preview=x.preview,
            created_at=x.created_at,
            version=x.version,
        )
        for x in pending
    ]


@operation(
    "garden.review.rejected",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenListIn,
    result=list[GardenReviewRejectedItem],
)
async def review_rejected(ctx: OpCtx, p: GardenListIn) -> list[GardenReviewRejectedItem]:
    """The proposals a person declined (ADR-0075), most recently declined
    first. They are kept, not deleted: read one with garden_review_read,
    take the decline back with garden_review_reopen, approve it directly, or
    remove it for good with garden_review_remove, echoing ``version``."""
    rejected = await review_svc.list_rejected(ctx.session, org_id=ctx.org_id, limit=p.limit)
    return [
        GardenReviewRejectedItem(
            note_id=r.note_id,
            title=r.title,
            humus_kind=r.humus_kind,
            origin_model_id=r.origin_model_id,
            preview=r.preview,
            created_at=r.created_at,
            rejected_at=r.rejected_at,
            version=r.version,
        )
        for r in rejected
    ]


def _action_out(note: Note) -> GardenReviewActionOut:
    return GardenReviewActionOut(
        note_id=note.id,
        review_state=note.review_state,
        origin_model_id=note.origin_model_id,
        rejected=note.review_state == "declined",
        version=note.version,
    )


@operation(
    "garden.review.approve",
    domain=GARDEN,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=GardenReviewActionIn,
    result=GardenReviewActionOut,
    targets=(Target("notes", "note_id"),),
)
async def review_approve(ctx: OpCtx, p: GardenReviewActionIn) -> GardenReviewActionOut:
    """Approve a generated note, pending or declined (ADR-0043, ADR-0075): it
    becomes effective and enters retrieval, search and listings; for a
    distillation, the source becomes humus if it is still inert. A person's
    act: a credential carrying a scope list cannot call it. Audited,
    idempotent. Pass ``expected_version`` from the listing to fail with
    ``stale_version`` if the note changed after you read it; ``reason`` is
    ignored."""
    note = await review_svc.approve_node(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        expected_version=p.expected_version,
    )
    return _action_out(note)


@operation(
    "garden.review.reject",
    domain=GARDEN,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=GardenReviewActionIn,
    result=GardenReviewActionOut,
    targets=(Target("notes", "note_id"),),
)
async def review_reject(ctx: OpCtx, p: GardenReviewActionIn) -> GardenReviewActionOut:
    """Decline a generated note (ADR-0043, ADR-0075): it stays out of the
    corpus and is kept, readable and reversible, among the declined ones --
    nothing deletes it; for a distillation, the source loses the humus mark
    unless another approved distillation still justifies it. A person's act:
    a credential carrying a scope list cannot call it. Audited, idempotent;
    ``expected_version`` as for approve."""
    note = await review_svc.decline_node(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        reason=p.reason,
        expected_version=p.expected_version,
    )
    return _action_out(note)


async def _on_decision(
    ctx: OpCtx, p: GardenReviewDecisionIn, *, approve: bool
) -> GardenReviewDecisionOut:
    by = await executor_identity(ctx)
    run = review_svc.approve_node_on_decision if approve else review_svc.reject_node_on_decision
    note = await run(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        expected_version=p.expected_version,
        decision_comment_id=p.decision_comment_id,
        executed_by_identity_id=by,
    )
    return GardenReviewDecisionOut(
        **_action_out(note).model_dump(), decision_comment_id=p.decision_comment_id
    )


_ON_DECISION_DOC = """{Verb} a generated note that a PERSON has decided to {verb}, on
    their behalf. You do not decide here: you carry out a decision.

    ``decision_comment_id`` is a comment the person wrote on one of the
    note's SOURCES (a proposed note cannot be commented on), after the note
    was generated, with a line ``{verb} <note id>`` (the full id or its first
    8 characters). The server checks that the person wrote it with their own
    login, not through an assistant, and otherwise refuses with
    ``garden.review_decision_invalid`` and a ``reason``. A message relayed to
    you, however clear, is not a decision: ask the person to write that
    comment. ``expected_version`` comes from the pending listing. The audit
    records you as the executor and the person as the one who decided."""


@operation(
    "garden.review.approve_on_decision",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenReviewDecisionIn,
    result=GardenReviewDecisionOut,
)
async def review_approve_on_decision(
    ctx: OpCtx, p: GardenReviewDecisionIn
) -> GardenReviewDecisionOut:
    return await _on_decision(ctx, p, approve=True)


@operation(
    "garden.review.reject_on_decision",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenReviewDecisionIn,
    result=GardenReviewDecisionOut,
)
async def review_reject_on_decision(
    ctx: OpCtx, p: GardenReviewDecisionIn
) -> GardenReviewDecisionOut:
    return await _on_decision(ctx, p, approve=False)


@operation(
    "garden.review.restore_source",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenRestoreSourceIn,
    result=GardenRestoreSourceOut,
)
async def review_restore_source(ctx: OpCtx, p: GardenRestoreSourceIn) -> GardenRestoreSourceOut:
    """Restore the original under a humus atom: un-archive the atom's
    ``hypha_of`` sources (preserved, never changed) and retire the atom (an
    approved atom is demoted, then declined, and stays reopenable). Nothing
    is hard-deleted and the provenance chain stays queryable. Idempotent."""
    res = await review_svc.restore_source(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        atom_note_id=p.note_id,
        reason=p.reason,
    )
    return GardenRestoreSourceOut(
        atom_note_id=res.atom_note_id,
        source_ids=res.source_ids,
        restored_source_ids=res.restored_source_ids,
        atom_retired=res.atom_retired,
    )


@operation(
    "garden.review.read",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenReviewReadIn,
    result=GardenReviewReadingOut,
)
async def review_read(ctx: OpCtx, p: GardenReviewReadIn) -> GardenReviewReadingOut:
    """Read a generated note in full, pending, declined or approved, with
    the whole text of the notes it was generated from, the checks attached
    to it and, for a revision, the original it replaces (ADR-0075,
    ADR-0076). This is what you read to check a proposal
    (garden_review_check) or to write a better one (garden_review_revise).

    A proposal is NOT part of the memory: ``review_state`` says so. Do not
    ground an answer on a 'proposed' or 'declined' text, and do not quote it
    as something the person wrote; only the person's approval makes it a
    note.

    The proposal, the original it revises and the sources share a budget
    of 24,000 bytes; a text cut to fit says ``body_truncated``, its whole
    ``body_bytes`` and a ``next_cursor``. Read the rest with
    garden_review_read_source before checking a claim against it."""
    r = await review_svc.read_node(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        budget=None if p.full_text else text_window.READ_BUDGET_BYTES,
    )
    return GardenReviewReadingOut(
        note_id=r.note_id,
        title=r.title,
        body=r.text.body,
        body_bytes=r.text.body_bytes,
        body_truncated=r.text.body_truncated,
        next_cursor=r.text.next_cursor,
        humus_kind=r.humus_kind,
        origin_model_id=r.origin_model_id,
        review_state=r.review_state,
        created_at=r.created_at,
        decided_at=r.decided_at,
        version=r.version,
        sources=[
            GardenReviewSourceOut(
                note_id=x.note_id,
                title=x.title,
                body=x.text.body,
                is_archived=x.is_archived,
                body_bytes=x.text.body_bytes,
                body_truncated=x.text.body_truncated,
                next_cursor=x.text.next_cursor,
            )
            for x in r.sources
        ],
        checks=[
            GardenReviewCheckOut(
                check_id=c.check_id,
                verdict=c.verdict,
                summary=c.summary,
                findings=[GardenReviewFindingIn(**f) for f in c.findings],
                checker_identity_id=c.checker_identity_id,
                checker_model_id=c.checker_model_id,
                note_version=c.note_version,
                stale=c.stale,
                created_at=c.created_at,
            )
            for c in r.checks
        ],
        revises=(
            GardenReviewRevisionRef(
                note_id=r.revises.note_id,
                title=r.revises.title,
                origin_model_id=r.revises.origin_model_id,
                review_state=r.revises.review_state,
                body=r.revises.text.body if r.revises.text else None,
                body_bytes=r.revises.text.body_bytes if r.revises.text else None,
                body_truncated=bool(r.revises.text and r.revises.text.body_truncated),
                next_cursor=r.revises.text.next_cursor if r.revises.text else None,
            )
            if r.revises
            else None
        ),
        revised_by=[
            GardenReviewRevisionRef(
                note_id=x.note_id,
                title=x.title,
                origin_model_id=x.origin_model_id,
                review_state=x.review_state,
            )
            for x in r.revised_by
        ],
    )


@operation(
    "garden.review.read_source",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenReviewSourceIn,
    result=GardenReviewSourceSliceOut,
)
async def review_read_source(ctx: OpCtx, p: GardenReviewSourceIn) -> GardenReviewSourceSliceOut:
    """Read the rest of a text garden_review_read cut, a window of up to
    24,000 bytes at a time: pass the ``next_cursor`` it gave and the text's
    id (a source, the original it revises, or the proposal itself), and
    call again with each ``next_cursor`` until there is none. If the text
    changed since the cursor was given, the answer is
    ``concurrency.stale_version``: read it again from garden_review_read."""
    sl = await review_svc.read_source(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        source_id=p.source_note_id,
        cursor=p.cursor,
    )
    return GardenReviewSourceSliceOut(
        source_note_id=sl.source_id,
        text=sl.text,
        total_bytes=sl.total_bytes,
        next_cursor=sl.next_cursor,
    )


@operation(
    "garden.review.check",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenReviewCheckIn,
    result=GardenReviewCheckOut,
)
async def review_check(ctx: OpCtx, p: GardenReviewCheckIn) -> GardenReviewCheckOut:
    """Check a generated note against its sources and attach the report to
    it (ADR-0076). Read it first with garden_review_read. List every claim
    the note makes, and for each say whether the sources support it, do not
    say it, or say otherwise, quoting the passage in ``evidence``. The
    verdict is ``supported`` only if every claim is.

    The check decides NOTHING: it is shown to the person beside the
    proposal, and the person approves or declines. If the note needs fixing,
    write the fixed version with garden_review_revise instead of describing
    it here. ``checker_model_id`` is your model's id."""
    check = await review_svc.submit_check(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        expected_version=p.expected_version,
        verdict=p.verdict,
        summary=p.summary,
        findings=[
            review_svc.Finding(
                claim=f.claim, status=f.status, evidence=f.evidence, comment=f.comment
            )
            for f in p.findings
        ],
        checker_model_id=p.checker_model_id,
        checker_identity_id=await executor_identity(ctx),
    )
    return GardenReviewCheckOut(
        check_id=check.id,
        verdict=check.verdict,
        summary=check.summary,
        findings=[GardenReviewFindingIn(**f) for f in check.findings],
        checker_identity_id=check.checker_identity_id,
        checker_model_id=check.checker_model_id,
        note_version=check.note_version,
        stale=False,
        created_at=check.created_at,
    )


@operation(
    "garden.review.revise",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenReviewReviseIn,
    result=GardenReviewReviseOut,
)
async def review_revise(ctx: OpCtx, p: GardenReviewReviseIn) -> GardenReviewReviseOut:
    """Replace a pending or declined generated note with a better version you
    wrote (ADR-0076): typically a distillation by a small model that missed,
    distorted or invented something. Read it with garden_review_read, write
    the whole new text grounded strictly in the sources, in the sources'
    language, and pass ``origin_model_id``.

    The revision is a new proposal from the same sources, born pending: the
    person still approves it. The original is declined with the reason
    'revised', kept and reopenable, and not counted against its model. An
    approved note is an ordinary note and cannot be revised here: that is
    ``review.state_conflict``, and you edit the note as any other."""
    note = await review_svc.revise_node(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        expected_version=p.expected_version,
        text=p.text,
        origin_model_id=p.origin_model_id,
    )
    return GardenReviewReviseOut(
        revision_note_id=note.id,
        # revise_node sets both on the revision it returns; the request's id
        # is the same value, and needs no narrowing.
        revises_note_id=p.note_id,
        review_state=note.review_state or "proposed",
        version=note.version,
    )


@operation(
    "garden.review.for_source",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenReviewNodeIn,
    result=list[GardenReviewForSourceItem],
)
async def review_for_source(ctx: OpCtx, p: GardenReviewNodeIn) -> list[GardenReviewForSourceItem]:
    """The notes generated from this note (distillations, patterns,
    seasons), newest first, each with its review state: 'proposed' (waiting
    for a person), 'declined' or 'approved'. Titles and states only."""
    rows = await review_svc.for_source(ctx.session, org_id=ctx.org_id, note_id=p.note_id)
    return [
        GardenReviewForSourceItem(
            note_id=x.note_id,
            title=x.title,
            humus_kind=x.humus_kind,
            review_state=x.review_state,
            created_at=x.created_at,
            decided_at=x.decided_at,
        )
        for x in rows
    ]


@operation(
    "garden.review.reopen",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenReviewGuardedIn,
    result=GardenReviewActionOut,
)
async def review_reopen(ctx: OpCtx, p: GardenReviewGuardedIn) -> GardenReviewActionOut:
    """Take a decline back: the declined note is pending again, back in
    garden_review_pending, and the decline stops counting against the model
    that wrote it. Nothing is decided by this: a person still approves or
    declines it. ``expected_version`` from the declined listing."""
    note = await review_svc.reopen_node(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        expected_version=p.expected_version,
    )
    return _action_out(note)


@operation(
    "garden.review.remove",
    domain=GARDEN,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=GardenReviewGuardedIn,
    result=GardenReviewRemoveOut,
    targets=(Target("notes", "note_id"),),
)
async def review_remove(ctx: OpCtx, p: GardenReviewGuardedIn) -> GardenReviewRemoveOut:
    """Delete a declined note for good, with its text, links and search
    entries. Irreversible, and only on a note a person already declined: a
    pending proposal cannot be thrown away unread. A person's act: a
    credential carrying a scope list cannot call it. ``expected_version``
    from the declined listing."""
    nid = await review_svc.remove_declined(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        note_id=p.note_id,
        expected_version=p.expected_version,
    )
    return GardenReviewRemoveOut(note_id=nid, removed=True)


# --------------------------------------------------------------------------
# Decisions handed over to assistants (ADR-0076, phase B)
# --------------------------------------------------------------------------


async def _decision_out(ctx: OpCtx, row: Any) -> GardenDelegatedDecisionOut:
    from mycelium_core.models.kg import KgEdge
    from mycelium_core.models.link_proposal import LinkProposal
    from mycelium_core.models.note import Note

    title: str | None = None
    if row.target_kind == "synthesis":
        n = await ctx.session.get(Note, row.target_id)
        title = n.title if n is not None else None
    elif row.target_kind == "link_proposal":
        p = await ctx.session.get(LinkProposal, row.target_id)
        if p is not None:
            a = await ctx.session.get(Note, p.source_note_id)
            b = await ctx.session.get(Note, p.target_note_id)
            title = f"{a.title if a else '?'} ↔ {b.title if b else '?'}"
    else:
        e = await ctx.session.get(KgEdge, row.target_id)
        title = e.predicate if e is not None else None
    return GardenDelegatedDecisionOut(
        decision_id=row.id,
        kind=row.kind,
        target_kind=row.target_kind,
        target_id=row.target_id,
        verdict=row.verdict,
        assistant_identity_id=row.assistant_identity_id,
        reason=row.reason,
        created_at=row.created_at,
        reversed_at=row.reversed_at,
        target_title=title,
    )


@operation(
    "garden.delegation.policy",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenNoArgs,
    result=GardenDelegationPolicyOut,
)
async def delegation_policy(ctx: OpCtx, _p: GardenNoArgs) -> GardenDelegationPolicyOut:
    """Which decisions the person handed over to assistants in this
    workspace. Read it before garden_delegated_decide: anything not listed
    is the person's to decide, and you leave it to them (with a check or a
    revision, if that helps)."""
    return GardenDelegationPolicyOut(
        granted=sorted(await delegation_svc.granted(ctx.session, org_id=ctx.org_id))
    )


@operation(
    "garden.delegation.decide",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenDelegatedDecideIn,
    result=GardenDelegatedDecisionOut,
)
async def delegation_decide(ctx: OpCtx, p: GardenDelegatedDecideIn) -> GardenDelegatedDecisionOut:
    """Take a decision the person handed over to assistants (ADR-0076):
    decline a synthesis, approve a synthesis whose current version has a
    check with the verdict 'supported', accept or reject a link proposal,
    approve a fact. Only for kinds listed by garden_delegation_policy;
    otherwise refused with garden.delegation_refused and a reason. Every
    decision is recorded with you as the decider, listed to the person, and
    reversible by them. Be conservative: when in doubt, leave it to the
    person."""
    row = await delegation_svc.decide(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        assistant_identity_id=await executor_identity(ctx),
        target_kind=p.target_kind,
        target_id=p.target_id,
        verdict=p.verdict,
        expected_version=p.expected_version,
        link_kind=p.link_kind,
        reason=p.reason,
    )
    return await _decision_out(ctx, row)


@operation(
    "garden.delegation.decisions",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenListIn,
    result=list[GardenDelegatedDecisionOut],
)
async def delegation_decisions(ctx: OpCtx, p: GardenListIn) -> list[GardenDelegatedDecisionOut]:
    """What assistants decided on the person's behalf, most recent first,
    with whether the person reversed it."""
    rows = await delegation_svc.list_decisions(ctx.session, org_id=ctx.org_id, limit=p.limit)
    return [await _decision_out(ctx, r) for r in rows]


@operation(
    "garden.delegation.revert",
    domain=GARDEN,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=GardenDelegatedRevertIn,
    result=GardenDelegatedDecisionOut,
    targets=(Target("delegated_decision", "decision_id"),),
)
async def delegation_revert(ctx: OpCtx, p: GardenDelegatedRevertIn) -> GardenDelegatedDecisionOut:
    """Take back a decision an assistant took: the thing is pending again,
    as before. A person's act."""
    row = await delegation_svc.revert(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, decision_id=p.decision_id
    )
    return await _decision_out(ctx, row)


@operation(
    "garden.delegation.stats",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenNoArgs,
    result=list[GardenDelegationStatsOut],
)
async def delegation_stats(ctx: OpCtx, _p: GardenNoArgs) -> list[GardenDelegationStatsOut]:
    """Per kind of decision: how many assistants took, how many the person
    reversed. The measure of whether a kind is safe to hand over."""
    return [
        GardenDelegationStatsOut(kind=x.kind, decided=x.decided, reversed=x.reversed)
        for x in await delegation_svc.stats(ctx.session, org_id=ctx.org_id)
    ]


@operation(
    "garden.review.accept_ratio",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenNoArgs,
    result=list[GardenAcceptRatioOut],
)
async def review_accept_ratio(ctx: OpCtx, _p: GardenNoArgs) -> list[GardenAcceptRatioOut]:
    """How often a person approved, rather than rejected, each model's
    generated notes (ADR-0043 D4), most-decided model first. ``ratio`` is
    null when nothing was decided yet: no signal, not 0%."""
    rows = await review_svc.accept_ratio_by_model(ctx.session, org_id=ctx.org_id)
    return [
        GardenAcceptRatioOut(
            model_id=r.model_id, approved=r.approved, rejected=r.rejected, ratio=r.ratio
        )
        for r in rows
    ]


# --------------------------------------------------------------------------
# What the classifier learned from the caller (ADR-0037)
# --------------------------------------------------------------------------


def _delta_out(d: learning_svc.FeatureDelta) -> GardenFeatureDeltaOut:
    return GardenFeatureDeltaOut(
        feature_key=d.feature_key, before=d.before, after=d.after, delta=d.delta
    )


@operation(
    "garden.learning.telemetry",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenTelemetryIn,
    result=GardenLearningTelemetryOut,
)
async def learning_telemetry(ctx: OpCtx, p: GardenTelemetryIn) -> GardenLearningTelemetryOut:
    """What the classifier learned from the caller (ADR-0037): the
    suggestion features they decline most (``reject_hotspots``, so they can
    be muted at the source) and the priors that moved most over
    ``drift_days`` (empty until a snapshot that old exists). The caller's own
    history only."""
    hotspots = await learning_svc.reject_hotspots(
        ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id, days=p.reject_days, limit=p.limit
    )
    drift = await learning_svc.prior_drift(
        ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id, days=p.drift_days, limit=p.limit
    )
    return GardenLearningTelemetryOut(
        reject_hotspots=[
            GardenRejectHotspotOut(
                suggestion_type=h.suggestion_type,
                feature_key=h.feature_key,
                declines=h.declines,
                last_declined_at=h.last_declined_at,
            )
            for h in hotspots
        ],
        drift=[_delta_out(d) for d in drift],
    )


@operation(
    "garden.learning.rollback",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenLearningRollbackIn,
    result=GardenLearningRollbackOut,
)
async def learning_rollback(ctx: OpCtx, p: GardenLearningRollbackIn) -> GardenLearningRollbackOut:
    """Rewind the caller's learned priors to their state at ``to`` (ADR-0037):
    the closest daily snapshot at or before it, plus the feedback since,
    written as a fresh checkpoint, so the rewind itself can be rewound. Only
    the caller's own priors; no note is touched. Returns the feature that
    moved most."""
    res = await learning_svc.rollback_priors(
        ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id, to=p.to
    )
    if res.top_change is None:
        summary = "No prior changed: the priors already matched that point in time."
    else:
        tc = res.top_change
        direction = "less" if tc.delta < 0 else "more"
        summary = (
            f"Rewound {res.features_changed} feature(s); the system is now {direction} "
            f"biased toward {tc.feature_key} ({tc.before:+.2f} -> {tc.after:+.2f})."
        )
    return GardenLearningRollbackOut(
        rolled_back_to=res.rolled_back_to,
        snapshot_at=res.snapshot_at,
        replayed_events=res.replayed_events,
        features_changed=res.features_changed,
        top_change=_delta_out(res.top_change) if res.top_change is not None else None,
        summary=summary,
    )


review_approve_on_decision.__doc__ = _ON_DECISION_DOC.format(Verb="Approve", verb="approve")
review_reject_on_decision.__doc__ = _ON_DECISION_DOC.format(Verb="Reject", verb="reject")


# --------------------------------------------------------------------------
# Written references (ADR-0073)
# --------------------------------------------------------------------------


async def _assert_target_readable(ctx: OpCtx, kind: str, target_id: uuid.UUID) -> None:
    """The target must be one the caller can open: a note on the usual
    terms (not in the bin, not awaiting review), a task, a tag."""
    from mycelium_core.services import notes as notes_svc
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_core.services import taxonomy as taxonomy_svc

    if kind == "note":
        await notes_svc.get_note(ctx.session, org_id=ctx.org_id, note_id=target_id)
    elif kind == "task":
        await tasks_svc.get_task(ctx.session, org_id=ctx.org_id, task_id=target_id)
    else:
        await taxonomy_svc.get_tag(ctx.session, org_id=ctx.org_id, tag_id=target_id)


@operation(
    "garden.references.backlinks",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenWrittenBacklinksIn,
    result=GardenWrittenBacklinksOut,
)
async def written_backlinks(ctx: OpCtx, p: GardenWrittenBacklinksIn) -> GardenWrittenBacklinksOut:
    """Where people WROTE a reference to a note, task or tag: a mention, a
    code chip or a bare code in a note part or a task description, with the
    sentence it sits in. This is the written layer beside the typed links of
    ``list_note_links``; ``also_typed`` says where the two overlap. Sources in
    the bin or awaiting review are left out, archived ones are labelled. An
    ``ambiguous`` entry is a code that names this target among others; a
    person resolves it with ``choose_reference_target``."""
    await _assert_target_readable(ctx, p.target_kind, p.target_id)
    rows = await references_svc.written_backlinks(
        ctx.session, org_id=ctx.org_id, target_kind=p.target_kind, target_id=p.target_id
    )
    return GardenWrittenBacklinksOut(
        backlinks=[
            GardenWrittenBacklink(
                reference_id=r.reference_id,
                status=r.status,
                syntax=r.syntax,
                source_kind=r.source_kind,
                note_id=r.note_id,
                part_id=r.part_id,
                task_id=r.task_id,
                title=r.title,
                source_archived=r.source_archived,
                quote_exact=r.quote_exact,
                quote_prefix=r.quote_prefix,
                quote_suffix=r.quote_suffix,
                also_typed=r.also_typed,
                first_seen_at=r.first_seen_at,
            )
            for r in rows
        ]
    )


@operation(
    "garden.references.choose",
    domain=GARDEN,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=GardenReferenceChooseIn,
    result=GardenReferenceChooseOut,
    targets=(
        Target("body_reference", "reference_id"),
        Target({"note": "notes", "task": "tasks"}, "target_id", by="target_kind"),
    ),
)
async def choose_reference(ctx: OpCtx, p: GardenReferenceChooseIn) -> GardenReferenceChooseOut:
    """Say which entity an ambiguous written code means (ADR-0073): its id
    must start with the code. The choice is kept on that occurrence for as
    long as the code stays in the text; the text itself is not changed. A
    person's act: no rule or model picks a target for them."""
    ref = await references_svc.choose_target(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        reference_id=p.reference_id,
        target_kind=p.target_kind,
        target_id=p.target_id,
    )
    return GardenReferenceChooseOut(
        reference_id=ref.id,
        status="resolved",
        target_kind=p.target_kind,
        target_id=p.target_id,
    )


# --------------------------------------------------------------------------
# Link proposals (ADR-0073 decision 7)
# --------------------------------------------------------------------------


@operation(
    "garden.link_proposals.submit",
    domain=GARDEN,
    kind=Kind.WRITE,
    access="notes:write",
    params=GardenProposalSubmitIn,
    result=GardenProposalSubmitOut,
)
async def proposal_submit(ctx: OpCtx, p: GardenProposalSubmitIn) -> GardenProposalSubmitOut:
    """Propose a note-to-note link nobody wrote. It is born proposed and
    takes effect only if a person accepts it, choosing the kind; the link
    then records you as its proposer and keeps ``evidence_ref``. A pair a
    person rejected is never accepted again from anyone. Your decisions are
    counted: ``garden_link_proposer_precision`` reports your precision."""
    res = await proposals_svc.submit(
        ctx.session,
        org_id=ctx.org_id,
        proposer=proposals_svc.identity_proposer(ctx.actor_id),
        source_note_id=p.source_note_id,
        target_note_id=p.target_note_id,
        evidence=p.evidence,
        evidence_ref=p.evidence_ref,
        score=p.score,
    )
    return GardenProposalSubmitOut(proposal_id=res.proposal_id, skipped=res.skipped)


@operation(
    "garden.link_proposals.queue",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenProposalQueueIn,
    result=GardenProposalQueueOut,
)
async def proposal_queue(ctx: OpCtx, p: GardenProposalQueueIn) -> GardenProposalQueueOut:
    """Open link proposals, best first, with who proposed each and why. The
    proposer's score orders the list and is not returned: a person shown a
    confidence anchors on it."""
    items = await proposals_svc.queue(
        ctx.session, org_id=ctx.org_id, note_id=p.note_id, limit=p.limit
    )
    return GardenProposalQueueOut(
        proposals=[
            GardenProposalItem(
                proposal_id=i.proposal_id,
                proposer=i.proposer,
                source_note_id=i.source_note_id,
                target_note_id=i.target_note_id,
                evidence=i.evidence,
                created_at=i.created_at,
            )
            for i in items
        ]
    )


@operation(
    "garden.link_proposals.shown",
    domain=GARDEN,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=GardenProposalShownIn,
    result=GardenProposalShownOut,
    targets=(Target("link_proposal", "proposal_ids"),),
)
async def proposal_shown(ctx: OpCtx, p: GardenProposalShownIn) -> GardenProposalShownOut:
    """Record that these proposals were shown to the calling person, in this
    order, on this surface. Only a person is exposed to a proposal."""
    n = await proposals_svc.record_shown(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        surface=p.surface,
        proposal_ids=p.proposal_ids,
    )
    return GardenProposalShownOut(recorded=n)


@operation(
    "garden.link_proposals.accept",
    domain=GARDEN,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=GardenProposalAcceptIn,
    result=GardenProposalAcceptOut,
    targets=(Target("link_proposal", "proposal_id"),),
)
async def proposal_accept(ctx: OpCtx, p: GardenProposalAcceptIn) -> GardenProposalAcceptOut:
    """Accept a proposed link with the kind the person chooses. A typed link
    is created and keeps its proposer; no text is edited. A person's act."""
    link = await proposals_svc.accept(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        proposal_id=p.proposal_id,
        kind=p.kind,
        swap=p.swap,
    )
    return GardenProposalAcceptOut(
        link_id=link.id,
        parent_note_id=link.parent_note_id,
        child_note_id=link.child_note_id,
        kind=link.kind,
        origin_proposer=link.origin_proposer or "",
    )


@operation(
    "garden.link_proposals.reject",
    domain=GARDEN,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=GardenProposalRejectIn,
    result=GardenProposalRejectOut,
    targets=(Target("link_proposal", "proposal_id"),),
)
async def proposal_reject(ctx: OpCtx, p: GardenProposalRejectIn) -> GardenProposalRejectOut:
    """Reject a proposed link. The pair is remembered and no proposer
    proposes it again; a person can still link it by hand."""
    await proposals_svc.reject(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, proposal_id=p.proposal_id
    )
    return GardenProposalRejectOut(proposal_id=p.proposal_id, status="rejected")


@operation(
    "garden.link_proposals.precision",
    domain=GARDEN,
    kind=Kind.READ,
    access="notes:read",
    params=GardenNoArgs,
    result=GardenProposerPrecisionOut,
)
async def proposer_precision(ctx: OpCtx, _p: GardenNoArgs) -> GardenProposerPrecisionOut:
    """Per proposer: proposals accepted, rejected, expired and open, how
    many showings were recorded, and precision (accepted over decided) with
    its 95% Wilson interval."""
    rows = await proposals_svc.precision(ctx.session, org_id=ctx.org_id)
    return GardenProposerPrecisionOut(
        proposers=[
            GardenProposerPrecision(
                proposer=r.proposer,
                accepted=r.accepted,
                rejected=r.rejected,
                expired=r.expired,
                open=r.open,
                shown=r.shown,
                precision=r.precision,
                ci_low=r.ci_low,
                ci_high=r.ci_high,
            )
            for r in rows
        ]
    )
