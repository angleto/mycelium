"""Access-counter stage: record an access to each blob the pipeline is
about to return. Side-effect only -- candidates pass through unchanged.

It appends to ``memory_blob_accesses`` and never writes ``memory_blobs``:
the counters there (read by the tier decay, ``memory.recompute_tier``) are
moved by ``memory_access.fold``, a single writer that takes its row locks in
id order. Updating the blob rows here held a lock on every hit until the
search committed, and overlapping searches deadlocked (docs/adr/0110).
"""

from __future__ import annotations

from dataclasses import dataclass

from mycelium_core.services import memory_access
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
        await memory_access.record(
            ctx.session, org_id=ctx.org_id, blob_ids=[c.blob_id for c in candidates]
        )
        return candidates
