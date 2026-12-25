"""The answer of a creation says what the new item resembles (docs/adr/0136).

The rule is ``services.similar_existing``; this says it on REST."""

from __future__ import annotations

from collections.abc import Sequence

from mycelium_api.deps import TenantCtx
from mycelium_api.op_routes import op_ctx
from mycelium_api.schemas import SimilarOut
from mycelium_core.models.note import Note
from mycelium_core.models.task import Task
from mycelium_core.services import similar_existing as svc


async def similar_tasks(ctx: TenantCtx, task: Task) -> list[SimilarOut] | None:
    return _out(await svc.to_task(ctx.session, task, may_read=op_ctx(ctx).may("tasks:read")))


async def similar_notes(ctx: TenantCtx, note: Note, text: str | None) -> list[SimilarOut] | None:
    return _out(
        await svc.to_note(ctx.session, note, text=text, may_read=op_ctx(ctx).may("notes:read"))
    )


def _out(found: Sequence[svc.Similar] | None) -> list[SimilarOut] | None:
    if found is None:
        return None
    return [SimilarOut(id=x.id, title=x.title, state=x.state) for x in found]
