"""A person's verdict on a suggestion, on the registry (ADR-0068).

Accepting splices the proposed text into the note part or task the
suggestion targets; rejecting disposes of somebody else's proposal. Both are
a person's: an agent carries out a person's written decision instead
(``accept_suggestion_on_decision``, docs/adr/0066).
"""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, Field

from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.operations import Kind, OpCtx, Target, executor_identity, operation
from mycelium_core.services import annotations as svc

ANNOTATIONS = "annotations"


class SuggestionVerdictIn(BaseModel):
    annotation_id: uuid.UUID = Field(description="The suggestion.")
    expected_version: int = Field(description="The suggestion's version you read.")


class SuggestionVerdictOut(BaseModel):
    id: uuid.UUID
    version: int
    status: Literal["accepted", "rejected"]


@operation(
    "annotations.suggestion.accept",
    domain=ANNOTATIONS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=SuggestionVerdictIn,
    result=SuggestionVerdictOut,
    targets=(Target("comments", "annotation_id"),),
)
async def accept_suggestion(ctx: OpCtx, p: SuggestionVerdictIn) -> SuggestionVerdictOut:
    """Accept a suggestion: splice the proposed text into the document body
    and mark it accepted. Refused as stale, changing nothing, if the target
    text has moved or gone. A person's act."""
    v = await svc.accept_suggestion(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        annotation_id=p.annotation_id,
        expected_version=p.expected_version,
        resolved_by_identity_id=await executor_identity(ctx),
        # Accepting rewrites the target body, so the service asks for write
        # on that family too; None for a caller with no scope list.
        granted_scopes=sorted(ctx.scope) if ctx.scope is not None else None,
    )
    return SuggestionVerdictOut(id=p.annotation_id, version=v, status="accepted")


@operation(
    "annotations.suggestion.reject",
    domain=ANNOTATIONS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=SuggestionVerdictIn,
    result=SuggestionVerdictOut,
    targets=(Target("comments", "annotation_id"),),
)
async def reject_suggestion(ctx: OpCtx, p: SuggestionVerdictIn) -> SuggestionVerdictOut:
    """Reject a pending suggestion; the document body is untouched. A
    person's act."""
    v = await svc.reject_suggestion(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        annotation_id=p.annotation_id,
        expected_version=p.expected_version,
        resolved_by_identity_id=await executor_identity(ctx),
    )
    return SuggestionVerdictOut(id=p.annotation_id, version=v, status="rejected")
