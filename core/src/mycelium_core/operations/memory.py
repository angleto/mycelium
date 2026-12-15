"""Memory operations (ADR-0068, ADR-0123).

For now one: changing how far a memory is recalled from. The older memory
tools and routes are still hand-written in ``mycelium_mcp.server`` and
``mycelium_api.routers.memory``; moving them here is a separate step.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field

from mycelium_core.models.memory_blob import Reach
from mycelium_core.operations import Kind, OpCtx, operation
from mycelium_core.services import memory as memory_svc

MEMORY = "memory"


class MemoryReachIn(BaseModel):
    blob_id: uuid.UUID
    reach: Reach = Field(
        description=(
            "'workspace': recalled from every project, labelled with its origin; "
            "'project': recalled from its origin project only."
        )
    )
    expected_reach: Reach = Field(
        description=(
            "The reach you read on the memory. If it changed since, nothing changes and "
            "the refusal names the current one."
        )
    )


class MemoryReachOut(BaseModel):
    blob_id: uuid.UUID
    origin_project_id: uuid.UUID | None
    reach: Reach


@operation(
    "memory.reach.set",
    domain=MEMORY,
    kind=Kind.WRITE,
    access="memory:write",
    params=MemoryReachIn,
    result=MemoryReachOut,
)
async def reach_set(ctx: OpCtx, p: MemoryReachIn) -> MemoryReachOut:
    """Change how far one memory is recalled from, in place (ADR-0123):
    widen a lesson found in one project to ``workspace`` so every project
    recalls it, or keep a fact to its origin with ``project``. Never copy a
    memory into another project: widen it. ``expected_reach`` is the reach
    you read (``blob.reach`` on a hit); a memory whose reach changed since is
    refused with the current one (memory.reach_changed). Member-level."""
    blob = await memory_svc.set_reach(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        blob_id=p.blob_id,
        reach=p.reach,
        expected_reach=p.expected_reach,
    )
    return MemoryReachOut(
        blob_id=blob.id, origin_project_id=blob.project_id, reach=Reach(blob.reach)
    )
