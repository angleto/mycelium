"""A move of a note the router decided about becomes feedback (docs/adr/0107).

When the router of an inbound connector has routed a note, or kept it in the
fallback, and somebody then moves the note to another project, that move is
the label the router's next evaluation needs: where the note belonged. It is
written to ``classification_feedback`` as ``suggestion_type='project'``, the
append-only log every other suggestion of the garden already uses, with the
router's decision as the suggestion and the person's choice as the override.

| decision | moved to              | action     |
|----------|-----------------------|------------|
| routed   | the fallback          | ``reject`` |
| routed   | another project, none | ``override`` |
| kept     | the suggested project | ``accept`` |
| kept     | anything else         | ``override`` |

Called from the one place a note's project changes,
``tag_assignment.set_structural``, which is why this module imports no
service: the router (``services.ingest_routing``) moves notes through
``tag_assignment``, and a module both sides import would close a cycle.

The router's own move is not feedback: while it moves a note the item is
still ``pending``, and only ``routed`` and ``kept`` items are read here. A
move by the system (a repair, a maintenance script) is not a judgement about
the note's content and is not recorded either.

What it does not cover: a move made before the router decided (the router
then skips the item, ``placed_by_person``, and nothing is recorded, though it
is a label too), and a note whose item is a tombstone.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.classification_feedback import PROJECT_ROUTING, ClassificationFeedback
from mycelium_core.models.ingest_connector import IngestItem, RoutingState
from mycelium_core.services import caller as caller_svc


def _action(item: IngestItem, to_project: uuid.UUID | None) -> str:
    if item.routing_state == RoutingState.routed.value:
        return "reject" if to_project == item.routing_fallback_project_id else "override"
    if to_project is not None and to_project == item.routing_suggested_project_id:
        return "accept"
    return "override"


async def on_note_project_changed(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note_id: uuid.UUID,
    from_project: uuid.UUID | None,
    to_project: uuid.UUID | None,
) -> None:
    caller = await caller_svc.current(session)
    if caller.cls is caller_svc.CallerClass.system:
        return
    items = (
        (
            await session.execute(
                select(IngestItem).where(
                    IngestItem.note_id == note_id,
                    IngestItem.routing_state.in_(
                        [RoutingState.routed.value, RoutingState.kept.value]
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    for item in items:
        session.add(
            ClassificationFeedback(
                org_id=org_id,
                user_id=actor_id,
                node_id=note_id,
                suggestion_type=PROJECT_ROUTING,
                suggestion_value={
                    "decision": item.routing_state,
                    "project_tag_id": _str(item.routing_suggested_project_id),
                    "fallback_project_tag_id": _str(item.routing_fallback_project_id),
                },
                action=_action(item, to_project),
                override_value={"project_tag_id": _str(to_project)},
                model_version=item.routing_model or "unknown",
                signals_snapshot={
                    "item_id": str(item.id),
                    "connector_id": str(item.connector_id),
                    "reason": item.routing_reason,
                    "score": item.routing_score,
                    "margin": item.routing_margin,
                    "from_project_tag_id": _str(from_project),
                    "caller": caller.cls.value,
                },
            )
        )
    if items:
        await session.flush()


def _str(value: uuid.UUID | None) -> str | None:
    return str(value) if value is not None else None


__all__ = ["on_note_project_changed"]
