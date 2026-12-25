"""Memory operations (ADR-0068, ADR-0123).

``memory.reach.set`` changes how far a memory is recalled from;
``memory.history`` reads the texts a memory has said; ``memory.exposures``
what the memories were served and used for (ADR-0135); ``memory.recall``
exposes the compact recall projection (task 53d0e70c) used by ``whoami`` and
ready for task-context composition. Older memory tools and routes are still
hand-written in ``mycelium_mcp.server`` and ``mycelium_api.routers.memory``;
moving them here is a separate step.
"""

from __future__ import annotations

import datetime
import uuid

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select

from mycelium_core.models.agent_token import AgentToken
from mycelium_core.models.ai_assistant import AiAssistant
from mycelium_core.models.identity import Identity
from mycelium_core.models.memory_blob import Reach
from mycelium_core.models.memory_exposure import CitingKind, ExposureEvent, RecallSurface
from mycelium_core.operations import Kind, OpCtx, operation, paging
from mycelium_core.operations.notes_views import TagBrief
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import memory_exposures, memory_history

MEMORY = "memory"


class MemoryReachIn(BaseModel):
    blob_id: uuid.UUID
    reach: Reach = Field(
        description=(
            "Which searches return the memory, never who reads it: every workspace "
            "member reads every memory. 'workspace': every search, labelled with its "
            "origin; 'project': a search filtered on its origin project or naming no "
            "project, not one filtered on another project."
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


class MemoryHistoryIn(BaseModel):
    blob_id: uuid.UUID
    at: AwareDatetime | None = Field(
        default=None,
        description=(
            "Only the text the memory had at this moment (ISO 8601 with an offset). "
            "Omitted: every text, the one it has now first."
        ),
    )


class MemoryTextOut(BaseModel):
    """One text of a memory: what it said from ``written_at`` until
    ``replaced_at`` (null: what it says now)."""

    text: str
    author_id: uuid.UUID | None = Field(
        description="The identity that wrote it; null when unknown or gone."
    )
    author: str | None = Field(description="That identity's handle.")
    author_kind: str | None = Field(description="'user' or 'ai_assistant'.")
    worker_id: uuid.UUID | None = Field(description="The working session it was written in.")
    origin_model_id: str | None = Field(description="The model the writer declared.")
    written_at: datetime.datetime
    replaced_at: datetime.datetime | None
    similarity: float | None = Field(description="How close the text that replaced it was.")


class MemoryHistoryOut(BaseModel):
    blob_id: uuid.UUID
    versions: list[MemoryTextOut]


class MemoryExposuresIn(BaseModel):
    event: ExposureEvent | None = Field(
        default=None,
        description=(
            "'served': a recall gave the memory; 'opened': somebody asked for it by "
            "its id, a weak sign of use; 'cited': a text names it, the sign of use. "
            "Omitted: all three."
        ),
    )
    blob_id: uuid.UUID | None = Field(default=None, description="Only this memory's rows.")
    limit: int = Field(default=100, ge=1, le=1000)
    cursor: str | None = Field(
        default=None, description="The next_cursor of the previous page, for the next one."
    )


class MemoryExposureOut(BaseModel):
    """One thing that happened to one memory. Identifiers and numbers: the
    text of a memory is read with its id."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    blob_id: uuid.UUID
    at: datetime.datetime
    event: ExposureEvent
    call_id: uuid.UUID | None = Field(description="The recall; its other rows share it.")
    rank: int | None = Field(description="Its place in what the recall gave, from 1.")
    surface: RecallSurface | None
    probability: float | None = Field(
        description="How likely the recall was to give it: 1 while nothing is drawn at random."
    )
    source_kind: CitingKind | None = Field(description="What cites it.")
    source_id: uuid.UUID | None
    worker_id: uuid.UUID | None = Field(description="The working session; null for a person.")
    task_id: uuid.UUID | None = Field(description="The task it was on, when that is known.")
    lease_id: uuid.UUID | None


class MemoryExposuresPage(BaseModel):
    items: list[MemoryExposureOut]
    next_cursor: str | None = None


class MemoryRecallIn(BaseModel):
    query: str | None = Field(
        default=None,
        description=(
            "Free-text recall query. When omitted, recalls the agent memory lane "
            "(channel 'agent') across every project, the same recall whoami runs."
        ),
    )
    project_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Project UUID: its memories plus every memory with reach 'workspace'. "
            "Omitted: every project."
        ),
    )
    no_project: bool = Field(
        default=False,
        description="Only memories written in no project; cannot be combined with project_id.",
    )
    channel_key: str | None = Field(
        default=None,
        max_length=64,
        description="Memory channel stable slug (e.g. 'agent', 'note').",
    )
    channel_tag_id: uuid.UUID | None = Field(
        default=None,
        description="Memory channel tag UUID; if given with channel_key both must agree.",
    )
    created_by: uuid.UUID | None = Field(
        default=None,
        description="Filter to memories authored by this identity UUID.",
    )
    limit: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Maximum number of recalled memories to return (default 5).",
    )
    snippet_chars: int | None = Field(
        default=memory_svc.WHOAMI_RECALL_SNIPPET_CHARS,
        ge=1,
        description=(
            "Character cap per memory snippet (default 200, matching whoami). "
            "Pass null for full text; over MCP one answer's texts share a byte "
            "budget, and one it cuts says text_truncated and text_chars "
            "(memory_get_blob reads it whole)."
        ),
    )
    include_tags: bool = Field(
        default=False,
        description="Include attached tags on each entry. Off by default to keep recall compact.",
    )
    operation_id: str | None = Field(
        default=None,
        max_length=128,
        description="Optional metering id; generated automatically when omitted.",
    )


class MemoryRecallEntryOut(BaseModel):
    """Compact recall entry shared by ``whoami``, REST ``GET /memory/recall``,
    MCP ``memory_recall``, CLI ``mycelium memory recall``, and task context
    composition (task 53d0e70c)."""

    id: uuid.UUID
    origin: str | None = None
    date: str
    author: str | None = None
    reach: Reach
    text: str
    text_truncated: bool | None = None
    text_chars: int | None = None
    tags: list[TagBrief] | None = None

    @classmethod
    def from_entry(cls, entry: memory_svc.RecallEntry) -> MemoryRecallEntryOut:
        return cls(
            id=entry.id,
            origin=entry.origin,
            date=entry.date,
            author=entry.author,
            reach=Reach(entry.reach),
            text=entry.text,
            text_truncated=True if entry.text_truncated else None,
            text_chars=entry.text_chars if entry.text_truncated else None,
            tags=(
                [TagBrief(id=g.id, kind=g.kind, name=g.name, color=g.color) for g in entry.tags]
                if entry.tags is not None
                else None
            ),
        )


async def _caller_handle(ctx: OpCtx) -> str | None:
    """Resolve the caller's handle the same way ``whoami`` does so default
    agent-lane recall uses the exact same query on every surface."""
    if ctx.agent_token_id is not None:
        row = (
            await ctx.session.execute(
                select(AiAssistant.handle, Identity.handle)
                .select_from(AgentToken)
                .join(AiAssistant, AiAssistant.id == AgentToken.assistant_id)
                .outerjoin(
                    Identity,
                    (Identity.ai_assistant_id == AiAssistant.id) & (Identity.org_id == ctx.org_id),
                )
                .where(AgentToken.id == ctx.agent_token_id)
            )
        ).first()
        if row is not None:
            a_handle, ident_handle = row
            return str(ident_handle or a_handle)
    u_handle = (
        await ctx.session.execute(
            select(Identity.handle).where(
                Identity.user_id == ctx.actor_id, Identity.org_id == ctx.org_id
            )
        )
    ).scalar_one_or_none()
    return str(u_handle) if u_handle is not None else None


@operation(
    "memory.recall",
    domain=MEMORY,
    kind=Kind.READ,
    access="search:read",
    params=MemoryRecallIn,
    result=list[MemoryRecallEntryOut],
)
async def recall(ctx: OpCtx, p: MemoryRecallIn) -> list[MemoryRecallEntryOut]:
    """Compact recall of workspace memories using the shared projection
    (id, origin, date, author, reach, text snippet; tags only when
    ``include_tags=True``). Without ``query``, runs the same agent-lane
    recall that ``whoami`` returns, so MCP, REST and CLI serve the exact same
    projection from one function. Member-level."""
    entries = await _recalled(ctx, p)
    await memory_exposures.served(
        ctx.session,
        org_id=ctx.org_id,
        surface=RecallSurface.memory_recall,
        blob_ids=[e.id for e in entries],
    )
    return [MemoryRecallEntryOut.from_entry(e) for e in entries]


async def _recalled(ctx: OpCtx, p: MemoryRecallIn) -> list[memory_svc.RecallEntry]:
    op_id = p.operation_id or f"recall:{uuid.uuid4()}"
    if (
        p.query is None
        and p.project_id is None
        and not p.no_project
        and p.channel_key is None
        and p.channel_tag_id is None
        and p.created_by is None
    ):
        handle = await _caller_handle(ctx)
        return await memory_svc.recall_agent_lane(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            handle=handle,
            operation_id=op_id,
            limit=p.limit,
            snippet_chars=p.snippet_chars,
            include_tags=p.include_tags,
        )

    query_text = p.query
    channel_key = p.channel_key
    if query_text is None:
        handle = await _caller_handle(ctx)
        query_text = memory_svc.agent_lane_query(handle)
        if channel_key is None and p.channel_tag_id is None:
            channel_key = memory_svc.AGENT_CHANNEL_KEY

    hits, _meta = await memory_svc.retrieve_with_meta(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        project_id=memory_svc.search_perimeter(p.project_id, no_project=p.no_project),
        query=query_text,
        operation_id=op_id,
        limit=p.limit,
        channel_tag_id=p.channel_tag_id,
        channel_key=channel_key,
        created_by=p.created_by,
    )
    return await memory_svc.project_recall(
        ctx.session,
        [h.blob for h in hits],
        snippet_chars=p.snippet_chars,
        include_tags=p.include_tags,
    )


@operation(
    "memory.exposures",
    domain=MEMORY,
    kind=Kind.READ,
    access="search:read",
    params=MemoryExposuresIn,
    result=MemoryExposuresPage,
)
async def exposures(ctx: OpCtx, p: MemoryExposuresIn) -> MemoryExposuresPage:
    """The register of the memories served and used, the oldest row first:
    which memory a recall gave, in what place, to which working session, on
    which task, and which text cited one afterwards. Rows are kept for a
    limited time and go with their memory. Pass ``next_cursor`` back as
    ``cursor`` for the next page. A row is dated when its call began: to keep
    up with the register, leave the last minute for the next round.
    Member-level."""
    after = paging.moment_and_id("memory.exposures", p.cursor)
    rows = await memory_exposures.page(
        ctx.session,
        org_id=ctx.org_id,
        event=p.event,
        blob_id=p.blob_id,
        after=after,
        limit=p.limit + 1,
    )
    items, next_cursor, _ = paging.page(list(rows), p.limit, lambda r: [r.at, r.id])
    return MemoryExposuresPage(
        items=[MemoryExposureOut.model_validate(r) for r in items], next_cursor=next_cursor
    )


@operation(
    "memory.history",
    domain=MEMORY,
    kind=Kind.READ,
    access="search:read",
    params=MemoryHistoryIn,
    result=MemoryHistoryOut,
)
async def history(ctx: OpCtx, p: MemoryHistoryIn) -> MemoryHistoryOut:
    """What one memory says and what it said: each text with who wrote it,
    in which working session, with which model and when. A write that repeats
    a memory replaces its text (``deduplicated`` in the answer of
    ``memory_write``), and the replaced one is kept here until the memory, a
    source it cited or the person who wrote it is erased. ``at`` answers only
    the text of that moment. Member-level."""
    blob = await memory_svc.get_blob(ctx.session, org_id=ctx.org_id, blob_id=p.blob_id)
    found = await memory_history.versions(ctx.session, memory=blob, at=p.at)
    return MemoryHistoryOut(
        blob_id=blob.id,
        versions=[
            MemoryTextOut(
                text=v.text,
                author_id=v.written_by,
                author=v.author,
                author_kind=v.author_kind,
                worker_id=v.worker_id,
                origin_model_id=v.origin_model_id,
                written_at=v.written_at,
                replaced_at=v.replaced_at,
                similarity=v.similarity,
            )
            for v in found
        ],
    )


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
