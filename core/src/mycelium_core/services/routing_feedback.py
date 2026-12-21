"""A move of a note a routing connector delivered becomes feedback (docs/adr/0107).

When somebody moves a note that an inbound connector with routing on
delivered, that move is the label the router's next evaluation needs: where
the note belonged. It is written to ``classification_feedback`` as
``suggestion_type='project'``, the append-only log every other suggestion of
the garden already uses, with the router's decision as the suggestion and
the new project as the override.

| decision          | moved to              | action       |
|-------------------|-----------------------|--------------|
| routed            | the fallback          | ``reject``   |
| routed            | the suggested project | ``accept``   |
| routed            | anything else, none   | ``override`` |
| kept              | the suggested project | ``accept``   |
| kept              | anything else         | ``override`` |
| pending, skipped  | anything              | ``override`` |

A routed note moved back to where the router had put it (after a move to
the fallback) is the person agreeing with the router, hence ``accept``. A
move before the router decided is recorded too, as ``pending``: it is a
label like any other, and it settles the item: the router then skips the
note (``placed_by_person``) wherever the move left it, the fallback
included (:func:`moved_while_pending`). The item itself is not written
here: the decision is the router's to record, under its own locks.

The same rows decide which notes are labels for the router's centroids
(:func:`labelled_by_person`): a note a routing connector delivered counts
only while the latest move recorded here was a person's and the note is
still where that person put it. A note the router placed, one still in the
fallback, and one an agent moved are the work of a model or of a default,
and the router must not learn from them.

Called from the one place a note's project changes,
``tag_assignment.set_structural``, which is why this module imports no
service but ``caller``: the router (``services.ingest_routing``) moves notes
through ``tag_assignment``, and a module both sides import would close a
cycle. Nothing here locks or writes the item: the mover holds the note's
row lock, and the order is the note, then the item (the router's and the
erasure's, ``ingest_routing.route_one``), so reading the item is all a move
may do with it.

Not recorded: the move of the connector that delivered the note (the
router's own move, or a re-delivery naming a project), and a move by the
system (a repair, a maintenance script), which is not a judgement about the
note's content. Each row is stamped with ``clock_timestamp()``, not the column's
default ``now()``: two moves in one transaction would otherwise share a
``ts``, and which of them is the latest, which is what the centroid reads,
would not be defined.
"""

from __future__ import annotations

import uuid

from sqlalchemy import String, cast, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from mycelium_core.models.classification_feedback import PROJECT_ROUTING, ClassificationFeedback
from mycelium_core.models.ingest_connector import IngestItem, RoutingState
from mycelium_core.services import caller as caller_svc

#: The actor kind a connector's session carries (``ingest_connectors``
#: authenticates it, the router opens it), with the connector as subject.
_CONNECTOR_KIND = "ingest_connector"


def _action(item: IngestItem, to_project: uuid.UUID | None) -> str:
    state = item.routing_state
    if state in (RoutingState.routed.value, RoutingState.kept.value):
        if to_project is not None and to_project == item.routing_suggested_project_id:
            return "accept"
        if state == RoutingState.routed.value and to_project == item.routing_fallback_project_id:
            return "reject"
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
                    IngestItem.note_id == note_id, IngestItem.routing_state.is_not(None)
                )
            )
        )
        .scalars()
        .all()
    )
    written = False
    for item in items:
        if caller.kind == _CONNECTOR_KIND and caller.subject_id == item.connector_id:
            continue
        session.add(
            ClassificationFeedback(
                org_id=org_id,
                user_id=actor_id,
                node_id=note_id,
                ts=func.clock_timestamp(),
                suggestion_type=PROJECT_ROUTING,
                suggestion_value={
                    "decision": item.routing_state,
                    "project_tag_id": _str(item.routing_suggested_project_id),
                    "fallback_project_tag_id": _str(item.routing_fallback_project_id),
                },
                action=_action(item, to_project),
                override_value={"project_tag_id": _str(to_project)},
                model_version=item.routing_model or "undecided",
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
        written = True
    if written:
        await session.flush()


async def moved_while_pending(
    session: AsyncSession, *, note_id: uuid.UUID, item_id: uuid.UUID
) -> bool:
    """True when a move of the note was recorded against this item while it
    was still pending. Read by the router's gate, which holds the note's
    row lock, so a move committed before it is seen and one after it waits."""
    row = (
        await session.execute(
            select(ClassificationFeedback.id)
            .where(
                ClassificationFeedback.node_id == note_id,
                ClassificationFeedback.suggestion_type == PROJECT_ROUTING,
                ClassificationFeedback.suggestion_value["decision"].astext
                == RoutingState.pending.value,
                ClassificationFeedback.signals_snapshot["item_id"].astext == str(item_id),
            )
            .limit(1)
        )
    ).first()
    return row is not None


def labelled_by_person(
    note_id: ColumnElement[uuid.UUID] | InstrumentedAttribute[uuid.UUID],
    project_id: ColumnElement[uuid.UUID] | InstrumentedAttribute[uuid.UUID],
) -> ColumnElement[bool]:
    """True when the latest move of the note recorded here was a person's,
    into ``project_id``; false when there is none. Correlated on the two
    columns of the enclosing query."""
    latest = (
        select(
            func.concat(
                ClassificationFeedback.signals_snapshot["caller"].astext,
                ":",
                ClassificationFeedback.override_value["project_tag_id"].astext,
            )
        )
        .where(
            ClassificationFeedback.node_id == note_id,
            ClassificationFeedback.suggestion_type == PROJECT_ROUTING,
        )
        .order_by(ClassificationFeedback.ts.desc())
        .limit(1)
        .scalar_subquery()
    )
    expected = func.concat(caller_svc.CallerClass.person.value, ":", cast(project_id, String))
    return func.coalesce(latest == expected, false())


def _str(value: uuid.UUID | None) -> str | None:
    return str(value) if value is not None else None


__all__ = ["labelled_by_person", "moved_while_pending", "on_note_project_changed"]
