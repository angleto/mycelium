"""Access-counter stage: record the rows the pipeline is about to return, so
that ``access_count`` / ``access_score`` / ``last_accessed_at`` are bumped on
them once the call has committed (``db.note_blobs_served``, which says why not
here). Side-effect only -- candidates pass through unchanged. Used by the
tier-recompute decay (memory.recompute_tier) to keep hot/warm/cold
honest.
"""

from __future__ import annotations

from dataclasses import dataclass

from mycelium_core.db import note_blobs_served
from mycelium_core.services.retrieval.types import Candidate, RetrievalContext, Stage


@dataclass
class AccessCounterStage(Stage):
    name: str = "access_counter"

    async def run(
        self,
        query: str,
        ctx: RetrievalContext,
        candidates: list[Candidate],
    ) -> list[Candidate]:
        if candidates:
            note_blobs_served(
                ctx.session, org_id=ctx.org_id, blob_ids=[c.blob_id for c in candidates]
            )
        return candidates
