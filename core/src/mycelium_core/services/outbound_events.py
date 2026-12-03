"""Workspace events for signed webhooks (docs/adr/0090).

The domain funnels call these after their write, in the same transaction:
``tasks.create_task``, ``tasks.set_state``, ``tasks.update_task`` when the
assignee changes, and ``notes.create_note``. Each call hands
:func:`webhooks.enqueue_workspace_event` a builder that runs only if a
workspace endpoint exists, inside its savepoint, so neither a missing endpoint
nor a fault here costs the write anything.

What a payload carries was decided with the owner (note fb36b7aa): the ids, the
title, the state, the project's id and name, the assignee's id and a link to
the app, so that a notification can be written from the event alone. Never a
description, a note body or a comment: a receiver that needs them reads them
with a key of its own.
"""

from __future__ import annotations

import datetime
import uuid
from collections.abc import Sequence

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.models.note import Note
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import webhooks
from mycelium_core.services.webhooks import WorkspaceEvent

_ENTITY_TASK = "task"
_ENTITY_NOTE = "note"


def _now() -> str:
    return datetime.datetime.now(tz=datetime.UTC).isoformat()


def _link(kind: str, entity_id: uuid.UUID) -> str:
    return f"{get_settings().frontend_base_url.rstrip('/')}/{kind}s/{entity_id}"


async def _actor_kind(session: AsyncSession) -> str:
    raw = (
        await session.execute(text("SELECT current_setting('app.current_actor_kind', true)"))
    ).scalar()
    return raw or "human_direct"


async def _project(
    session: AsyncSession, *, task_id: uuid.UUID | None = None, note_id: uuid.UUID | None = None
) -> tuple[uuid.UUID, str] | None:
    """The single project tag (ADR-0021: at most one), or None."""
    if task_id is not None:
        stmt = (
            select(Tag.id, Tag.name)
            .join(TaskTag, TaskTag.tag_id == Tag.id)
            .where(TaskTag.task_id == task_id, Tag.kind == TagKind.project)
        )
    else:
        stmt = (
            select(Tag.id, Tag.name)
            .join(NoteTag, NoteTag.tag_id == Tag.id)
            .where(NoteTag.note_id == note_id, Tag.kind == TagKind.project)
        )
    row = (await session.execute(stmt.limit(1))).first()
    return (row[0], row[1]) if row is not None else None


async def _state(session: AsyncSession, state_id: uuid.UUID) -> dict[str, object]:
    row = (
        await session.execute(
            select(WorkflowState.name, WorkflowState.is_terminal).where(
                WorkflowState.id == state_id
            )
        )
    ).one()
    return {"id": str(state_id), "name": row[0], "terminal": bool(row[1])}


def _envelope(event: str, org_id: uuid.UUID, actor_kind: str) -> dict[str, object]:
    return {
        "event": event,
        "occurred_at": _now(),
        "schema_version": webhooks.PAYLOAD_SCHEMA_VERSION,
        "workspace_id": str(org_id),
        "actor_kind": actor_kind,
    }


async def _task_body(
    session: AsyncSession, task: Task
) -> tuple[dict[str, object], uuid.UUID | None]:
    project = await _project(session, task_id=task.id)
    body: dict[str, object] = {
        "id": str(task.id),
        "title": task.title,
        "state": await _state(session, task.state_id),
        "project": {"id": str(project[0]), "name": project[1]} if project else None,
        "assignee_id": str(task.assignee_id) if task.assignee_id else None,
        "due_date": task.due_date.isoformat() if task.due_date else None,
        "url": _link(_ENTITY_TASK, task.id),
    }
    return body, (project[0] if project else None)


async def _load_task(session: AsyncSession, task_id: uuid.UUID) -> Task:
    # populate_existing: the funnels write with Core UPDATEs, which the
    # identity map does not see.
    return (
        await session.execute(
            select(Task).where(Task.id == task_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


async def task_created(session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID) -> int:
    async def build() -> Sequence[WorkspaceEvent]:
        task = await _load_task(session, task_id)
        body, project_id = await _task_body(session, task)
        payload = {**_envelope(webhooks.EVENT_TASK_CREATED, org_id, await _actor_kind(session))}
        payload["task"] = body
        return [
            WorkspaceEvent(
                event_type=webhooks.EVENT_TASK_CREATED,
                entity=_ENTITY_TASK,
                entity_id=task_id,
                project_tag_id=project_id,
                payload=payload,
                dedupe_key=f"{webhooks.EVENT_TASK_CREATED}:{task_id}",
            )
        ]

    return await webhooks.enqueue_workspace_event(session, org_id=org_id, build=build)


async def task_state_changed(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    from_state_id: uuid.UUID,
    version: int,
) -> int:
    """``task.state_changed``, and ``task.closed`` beside it when the state
    moved into is terminal. ``version`` is the task's version after the move:
    with the task id it names this move and no other, so the dedupe key
    collapses a retry of the same move and never two different moves."""

    async def build() -> Sequence[WorkspaceEvent]:
        task = await _load_task(session, task_id)
        body, project_id = await _task_body(session, task)
        actor_kind = await _actor_kind(session)
        change = {"from_state": await _state(session, from_state_id)}
        events = []
        names = [webhooks.EVENT_TASK_STATE_CHANGED]
        if body["state"]["terminal"]:  # type: ignore[index]
            names.append(webhooks.EVENT_TASK_CLOSED)
        for name in names:
            payload = _envelope(name, org_id, actor_kind)
            payload["task"] = body
            payload["change"] = change
            events.append(
                WorkspaceEvent(
                    event_type=name,
                    entity=_ENTITY_TASK,
                    entity_id=task_id,
                    project_tag_id=project_id,
                    payload=payload,
                    dedupe_key=f"{name}:{task_id}:{version}",
                )
            )
        return events

    return await webhooks.enqueue_workspace_event(session, org_id=org_id, build=build)


async def task_assigned(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    previous_assignee_id: uuid.UUID | None,
    version: int,
) -> int:
    """The task's assignee (``tasks.assignee_id``, an identity) changed to
    someone. Clearing it is not an assignment and sends nothing."""

    async def build() -> Sequence[WorkspaceEvent]:
        task = await _load_task(session, task_id)
        if task.assignee_id is None:
            return []
        body, project_id = await _task_body(session, task)
        payload = _envelope(webhooks.EVENT_TASK_ASSIGNED, org_id, await _actor_kind(session))
        payload["task"] = body
        payload["change"] = {
            "previous_assignee_id": str(previous_assignee_id) if previous_assignee_id else None
        }
        return [
            WorkspaceEvent(
                event_type=webhooks.EVENT_TASK_ASSIGNED,
                entity=_ENTITY_TASK,
                entity_id=task_id,
                project_tag_id=project_id,
                payload=payload,
                dedupe_key=f"{webhooks.EVENT_TASK_ASSIGNED}:{task_id}:{version}",
            )
        ]

    return await webhooks.enqueue_workspace_event(session, org_id=org_id, build=build)


async def note_created(session: AsyncSession, *, org_id: uuid.UUID, note_id: uuid.UUID) -> int:
    async def build() -> Sequence[WorkspaceEvent]:
        note = (await session.execute(select(Note).where(Note.id == note_id))).scalar_one()
        project = await _project(session, note_id=note_id)
        payload = _envelope(webhooks.EVENT_NOTE_CREATED, org_id, await _actor_kind(session))
        payload["note"] = {
            "id": str(note.id),
            "title": note.title,
            "kind": note.kind.value,
            "project": {"id": str(project[0]), "name": project[1]} if project else None,
            "url": _link(_ENTITY_NOTE, note.id),
        }
        return [
            WorkspaceEvent(
                event_type=webhooks.EVENT_NOTE_CREATED,
                entity=_ENTITY_NOTE,
                entity_id=note_id,
                project_tag_id=project[0] if project else None,
                payload=payload,
                dedupe_key=f"{webhooks.EVENT_NOTE_CREATED}:{note_id}",
            )
        ]

    return await webhooks.enqueue_workspace_event(session, org_id=org_id, build=build)


__all__ = ["note_created", "task_assigned", "task_created", "task_state_changed"]
