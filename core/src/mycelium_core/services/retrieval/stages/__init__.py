"""Canonical retrieval stages. Other stages (CrossEncoderReranker,
HyDE, DedupeBySource, Snippet) land here as separate modules when
their owning task drops them in."""

from __future__ import annotations

from mycelium_core.services.retrieval.stages.access import AccessCounterStage
from mycelium_core.services.retrieval.stages.dedupe import DedupeBySourceStage
from mycelium_core.services.retrieval.stages.fusion import RRFFusionStage
from mycelium_core.services.retrieval.stages.graph_proximity import (
    GraphGate,
    GraphProximityStage,
)
from mycelium_core.services.retrieval.stages.humus import (
    HUMUS_PROVENANCE,
    humus_blob_predicate,
    ineffective_source_blob_exclusion,
    proposed_note_blob_exclusion,
)
from mycelium_core.services.retrieval.stages.lexical import LexicalFTSStage
from mycelium_core.services.retrieval.stages.order_limit import (
    GraderMinStage,
    LimitStage,
    OrderingStage,
    RelativeFloorStage,
)
from mycelium_core.services.retrieval.stages.rerank import (
    CrossEncoderRerankerStage,
    RerankGate,
    RerankOutcome,
    combine_outcomes,
)
from mycelium_core.services.retrieval.stages.semantic import SemanticDenseStage
from mycelium_core.services.retrieval.stages.trace import RetrievalTraceStage

__all__ = [
    "HUMUS_PROVENANCE",
    "AccessCounterStage",
    "CrossEncoderRerankerStage",
    "DedupeBySourceStage",
    "GraderMinStage",
    "GraphGate",
    "GraphProximityStage",
    "LexicalFTSStage",
    "LimitStage",
    "OrderingStage",
    "RRFFusionStage",
    "RelativeFloorStage",
    "RerankGate",
    "RerankOutcome",
    "RetrievalTraceStage",
    "SemanticDenseStage",
    "combine_outcomes",
    "humus_blob_predicate",
    "ineffective_source_blob_exclusion",
    "proposed_note_blob_exclusion",
]
