"""Structural tag assignment for tasks and notes (docs/adr/0003 unified
tags, docs/adr/0021 note perimeter).

The invariant this module owns: a TASK carries exactly one tag of kind
client and exactly one of kind project; a NOTE carries exactly one
client and AT MOST one project (a projectless note is a first-class
state, filed in no project, ``memory_blobs.project_id`` NULL -- see
core/tests/test_f6b_notes.py; a project files and filters, it does not
restrict who reads: every member of the workspace does, ADR-0101).
Whenever an entity carries a project, its client IS that project's
``project_profile.client_tag_id``: the project is the truth, the
client is derived from it.

This module is the ONLY place allowed to INSERT or DELETE a
``task_tags`` / ``note_tags`` row whose tag is of kind client or
project. Routing every door (HTTP, MCP, CLI, importers) through here is
what makes the invariant hold; ``generic`` tags stay unconstrained
many-to-many and go through ``attach_generic`` / ``detach_generic``.
``memory_channel`` tags belong to memory blobs only and are refused on
notes and tasks (``CHANNEL_NOT_ENTITY_TAG``).

Not in scope: RBAC and entity existence. The calling service keeps its
``require_role`` + ``get_task`` / ``get_note`` gate before delegating
here, exactly as it does today. Audit is in scope: every write below
logs the same ``attach_tag`` / ``detach_tag`` action the previous
per-service code logged, so a caller must not log it a second time.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import delete, insert, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.note import Note
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.tag import STRUCTURAL_TAG_KINDS, Tag, TagKind
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.services import audit, routing_feedback, taxonomy

Entity = Literal["task", "note"]

_STRUCTURAL_KINDS = STRUCTURAL_TAG_KINDS
# Free-form entity facets: only ``generic`` tags may be attached to notes
# and tasks. ``memory_channel`` tags classify memory blobs (and indexers
# stamp the system channel on index blobs); allowing them on notes or tasks
# leaked note/task index blobs into the agent memory lane.
_FREEFORM_KINDS: tuple[TagKind, ...] = (TagKind.generic,)


@dataclass(frozen=True, slots=True)
class Structural:
    """The structural pair an entity must end up with, plus the
    free-form tags the caller asked for.

    ``generic_ids`` is echoed back deduped and in request order purely
    so a create path can attach them after the pair; ``set_structural``
    does not touch them (they are unconstrained).
    """

    client_tag_id: uuid.UUID
    project_tag_id: uuid.UUID | None
    generic_ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True, slots=True)
class OnlyFrom:
    """A move conditional on where the entity is: applied only while its
    project is still ``project_tag_id`` (None: no project). The router of an
    inbound connector reads a note's project, scores it, then moves it; a
    person's move committed in between must win (docs/adr/0107)."""

    project_tag_id: uuid.UUID | None


def _junction(
    entity: Entity,
) -> tuple[type[TaskTag] | type[NoteTag], InstrumentedAttribute[uuid.UUID]]:
    """Junction model + owner column. ``task_tags`` and ``note_tags``
    are the same shape (docs/adr/0003), so one mapping keeps the rest of
    the module entity-agnostic."""
    if entity == "task":
        return TaskTag, TaskTag.task_id
    return NoteTag, NoteTag.note_id


def _link(
    entity: Entity, *, org_id: uuid.UUID, entity_id: uuid.UUID, tag_id: uuid.UUID
) -> TaskTag | NoteTag:
    if entity == "task":
        return TaskTag(org_id=org_id, task_id=entity_id, tag_id=tag_id)
    return NoteTag(org_id=org_id, note_id=entity_id, tag_id=tag_id)


def _dedupe(ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    """Order-preserving dedupe: a caller repeating a tag id means the
    same tag, it is not an error."""
    return list(dict.fromkeys(ids))


async def _load_kinds(session: AsyncSession, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, TagKind]:
    """``id -> kind`` for every requested tag in ONE query. RLS hides
    another workspace's tags, so a foreign id simply does not come back
    and is reported as TAG_NOT_FOUND -- the same answer the previous
    ``tasks._require_tag`` / ``notes.attach_tag`` lookups gave. Archived
    tags are still attachable: archiving only removes a tag from the
    pickers (``taxonomy.list_tags``), it never orphans what it holds."""
    if not ids:
        return {}
    rows = (await session.execute(select(Tag.id, Tag.kind).where(Tag.id.in_(list(ids))))).all()
    kinds: dict[uuid.UUID, TagKind] = {tag_id: kind for tag_id, kind in rows}
    if any(tag_id not in kinds for tag_id in ids):
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    return kinds


async def _kind_of(session: AsyncSession, tag_id: uuid.UUID) -> TagKind:
    kind = (await session.execute(select(Tag.kind).where(Tag.id == tag_id))).scalar_one_or_none()
    if kind is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    return kind


async def _client_of_project(session: AsyncSession, project_tag_id: uuid.UUID) -> uuid.UUID:
    client_tag_id = (
        await session.execute(
            select(ProjectProfile.client_tag_id).where(ProjectProfile.tag_id == project_tag_id)
        )
    ).scalar_one_or_none()
    if client_tag_id is None:
        # Every project has exactly one client. A project tag with no
        # profile row (or a NULL client) is broken taxonomy, not a
        # caller mistake we can paper over by inventing a client.
        raise DomainError(MessageCode.PROJECT_CLIENT_REQUIRED)
    return client_tag_id


async def _current_structural(
    session: AsyncSession, *, entity: Entity, entity_id: uuid.UUID
) -> dict[uuid.UUID, TagKind]:
    """The entity's currently attached client/project tags (id -> kind).
    Zero to two rows once the invariant holds; legacy rows in excess are
    simply replaced by the next ``set_structural``."""
    model, owner = _junction(entity)
    rows = (
        await session.execute(
            select(Tag.id, Tag.kind)
            .join(model, model.tag_id == Tag.id)
            .where(owner == entity_id, Tag.kind.in_(_STRUCTURAL_KINDS))
        )
    ).all()
    return {tag_id: kind for tag_id, kind in rows}


def _pick(current: dict[uuid.UUID, TagKind], kind: TagKind) -> uuid.UUID | None:
    for tag_id, tag_kind in current.items():
        if tag_kind is kind:
            return tag_id
    return None


@dataclass(frozen=True)
class Named:
    """What a bag of tag ids names: at most one project and one client, and
    the free-form tags."""

    client_tag_id: uuid.UUID | None
    project_tag_id: uuid.UUID | None
    generic_ids: tuple[uuid.UUID, ...]


async def read_named(
    session: AsyncSession,
    *,
    requested: Sequence[uuid.UUID] = (),
    project_tag_id: uuid.UUID | None = None,
    client_tag_id: uuid.UUID | None = None,
) -> Named:
    """Sort the tags a caller names, refusing what no entity can carry: an
    unknown tag, a tag of another kind passed as the project or the client, a
    memory channel, two projects, two clients."""
    ordered = _dedupe([*requested, *(t for t in (project_tag_id, client_tag_id) if t is not None)])
    kinds = await _load_kinds(session, ordered)
    if project_tag_id is not None and kinds[project_tag_id] is not TagKind.project:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    if client_tag_id is not None and kinds[client_tag_id] is not TagKind.client:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    if any(kinds[t] is TagKind.memory_channel for t in ordered):
        raise DomainError(MessageCode.CHANNEL_NOT_ENTITY_TAG)
    projects = [t for t in ordered if kinds[t] is TagKind.project]
    clients = [t for t in ordered if kinds[t] is TagKind.client]
    if len(clients) > 1:
        raise DomainError(MessageCode.TAG_MULTIPLE_CLIENTS)
    if len(projects) > 1:
        raise DomainError(MessageCode.TAG_MULTIPLE_PROJECTS)
    return Named(
        client_tag_id=clients[0] if clients else None,
        project_tag_id=projects[0] if projects else None,
        generic_ids=tuple(t for t in ordered if kinds[t] in _FREEFORM_KINDS),
    )


async def resolve_structural(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entity: Entity,
    requested: Sequence[uuid.UUID] = (),
    project_tag_id: uuid.UUID | None = None,
    client_tag_id: uuid.UUID | None = None,
) -> Structural:
    """Resolve an arbitrary bag of tag ids into the structural pair the
    entity must end up with, without writing anything.

    The project decides the client. A client the CALLER named (either in
    ``requested`` or as ``client_tag_id``) that disagrees with the
    resolved project's client is a contradiction stated in one call, so
    it is refused rather than silently dropped; moving an entity to
    another client is done by attaching that client's project
    (``move_to_project``), which is a MOVE, not an error.

    A task with no project gets the default one (no orphan tasks); a
    note keeps ``project_tag_id=None`` and falls back to the default
    client: filed in no project, not a defect.
    """
    named = await read_named(
        session,
        requested=requested,
        project_tag_id=project_tag_id,
        client_tag_id=client_tag_id,
    )
    project = named.project_tag_id
    named_client = named.client_tag_id
    if project is None and entity == "task":
        # No orphan tasks: a task with no project falls back to the
        # default "General" project under the default "Personal" client.
        project = await taxonomy.ensure_default_project(session, org_id=org_id, actor_id=actor_id)
    if project is not None:
        client = await _client_of_project(session, project)
        if named_client is not None and named_client != client:
            raise DomainError(MessageCode.TAG_CLIENT_PROJECT_MISMATCH)
    elif named_client is not None:
        client = named_client
    else:
        client = await taxonomy.ensure_default_client(session, org_id=org_id, actor_id=actor_id)
    return Structural(
        client_tag_id=client,
        project_tag_id=project,
        generic_ids=named.generic_ids,
    )


async def set_structural(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entity: Entity,
    entity_id: uuid.UUID,
    structural: Structural,
    on_create: bool = False,
    only_from: OnlyFrom | None = None,
) -> bool:
    """Write the resolved pair, replacing whatever client/project rows
    the entity had. Free-form tags are left alone. False, with nothing
    written, only when ``only_from`` names a project the entity is no
    longer in.

    A note's row is locked first (``FOR UPDATE``), so two moves of one note
    are serialised: each reads the project the other wrote, never the one
    both started from. Without it a conditional move could check, see the
    project it expected, and then overwrite a move committed after the
    check. Only notes: a task's moves go through the workflow, which has its
    own row discipline.

    ``on_create`` suppresses the audit row: the entity's own ``create``
    row already records the genesis, and ``attach_tag`` is in the
    co-activity touch allow-list (services/coactivity.py). Logging one
    per creation would turn "was born in a project" into "someone worked
    on it", forging exactly the spurious clique between everything made
    in one session that the aggregator excludes ``create`` to avoid.
    """
    if entity == "note":
        await session.execute(select(Note.id).where(Note.id == entity_id).with_for_update(of=Note))
    current = await _current_structural(session, entity=entity, entity_id=entity_id)
    if only_from is not None and _pick(current, TagKind.project) != only_from.project_tag_id:
        return False
    desired = [structural.client_tag_id]
    if structural.project_tag_id is not None:
        desired.append(structural.project_tag_id)
    if set(current) == set(desired):
        # Idempotent re-assignment: nothing to write, nothing to log,
        # and the blobs already sit on the right perimeter -- the same
        # early exit the previous duplicate-row attach path took.
        return True
    if entity == "task" and _pick(current, TagKind.project) != structural.project_tag_id:
        # Another project may be another workflow: a model moving a waiting
        # task there moved its state and could pick a higher threshold
        # (second verification of task f17b0650). Lazy import: escalations
        # reaches tasks through workflow.
        from mycelium_core.services import escalations as escalations_svc

        await escalations_svc.assert_not_waiting(session, task_id=entity_id)
    model, owner = _junction(entity)
    if current:
        await session.execute(
            delete(model).where(owner == entity_id, model.tag_id.in_(list(current)))
        )
        # The DELETE must reach the DB BEFORE the INSERTs: SQLAlchemy's
        # natural unit-of-work order is INSERT-then-DELETE, which would
        # expose an entity carrying two clients halfway through a swap.
        await session.flush()
    for tag_id in desired:
        session.add(_link(entity, org_id=org_id, entity_id=entity_id, tag_id=tag_id))
    await session.flush()
    if entity == "task":
        # The task's blob carries its tags, and its project tag is what puts
        # it in a project under ADR-0114: it follows the move here, where the
        # junction is final. Lazy import: task_search reaches tasks.
        from mycelium_core.services import task_search

        await task_search.sync_task_blob_tags(session, task_ids=[entity_id])
    if entity == "note":
        # A project change moves the note's retrieval perimeter: re-scope
        # its indexed blobs now so a search filtered on the project finds
        # them immediately (task
        # 1d152747), and only once the final state is written -- reading
        # it between the DELETE and the INSERT would scope to nothing. A
        # client change alone moves no perimeter, but the blobs carry the
        # note's client tag and it follows too (ADR-0114). Lazy import:
        # note_search imports notes, notes imports us.
        from mycelium_core.services import note_search

        if _pick(current, TagKind.project) != structural.project_tag_id:
            await note_search.rescope_note_blobs(session, org_id=org_id, note_id=entity_id)
        else:
            await note_search.sync_note_blob_tags(session, note_ids=[entity_id])
        if not on_create:
            # A note an inbound connector's router decided about, moved by
            # somebody: the label its next evaluation reads (docs/adr/0107).
            await routing_feedback.on_note_project_changed(
                session,
                org_id=org_id,
                actor_id=actor_id,
                note_id=entity_id,
                from_project=_pick(current, TagKind.project),
                to_project=structural.project_tag_id,
            )
    if entity == "task" and _pick(current, TagKind.project) != structural.project_tag_id:
        # Another project may mean another workflow, and a state of the old
        # one would leave the task unable to move (task e052b320). A no-op
        # when the state is already in the new project's workflow, as it is
        # for a task just created there. Lazy import: tasks imports us.
        from mycelium_core.services import tasks as tasks_svc

        await tasks_svc.realign_state(
            session, org_id=org_id, actor_id=actor_id, task_id=entity_id, cause="project_moved"
        )
    if on_create:
        return True
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=entity,
        entity_id=entity_id,
        action="attach_tag" if set(desired) - set(current) else "detach_tag",
        diff={
            "client_tag_id": str(structural.client_tag_id),
            "project_tag_id": (
                str(structural.project_tag_id) if structural.project_tag_id is not None else None
            ),
        },
    )
    return True


async def attach_generic(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entity: Entity,
    entity_id: uuid.UUID,
    tag_id: uuid.UUID,
    on_create: bool = False,
) -> None:
    """Attach a free-form facet. A client/project tag is refused here:
    it would bypass the structural resolution and can only be assigned
    through ``set_structural`` / ``move_to_project`` / ``set_client``.

    ``on_create`` suppresses the audit row for the same reason it does in
    ``set_structural``: tagging at birth is genesis, and the pre-invariant
    create paths wrote these junction rows with no audit row at all."""
    kind = await _kind_of(session, tag_id)
    if kind is TagKind.memory_channel:
        raise DomainError(MessageCode.CHANNEL_NOT_ENTITY_TAG)
    if kind not in _FREEFORM_KINDS:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    try:
        # Savepoint: re-attaching the same pair is idempotent, the
        # junction PK is the arbiter, and the outer transaction survives.
        async with session.begin_nested():
            session.add(_link(entity, org_id=org_id, entity_id=entity_id, tag_id=tag_id))
            await session.flush()
    except IntegrityError:
        return
    if entity == "task":
        from mycelium_core.services import task_search

        await task_search.sync_task_blob_tags(session, task_ids=[entity_id])
    if on_create:
        return
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=entity,
        entity_id=entity_id,
        action="attach_tag",
    )


async def detach_generic(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entity: Entity,
    entity_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    """Remove a free-form facet. Detaching a client or a project is not
    done here: for a task it is refused (TAG_STRUCTURAL_REQUIRED, the
    caller's gate), for a note's project it is ``clear_project``."""
    kind = await _kind_of(session, tag_id)
    if kind is TagKind.memory_channel:
        raise DomainError(MessageCode.CHANNEL_NOT_ENTITY_TAG)
    if kind not in _FREEFORM_KINDS:
        raise DomainError(MessageCode.TAG_KIND_MISMATCH)
    model, owner = _junction(entity)
    await session.execute(delete(model).where(owner == entity_id, model.tag_id == tag_id))
    if entity == "task":
        from mycelium_core.services import task_search

        await task_search.sync_task_blob_tags(session, task_ids=[entity_id])
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=entity,
        entity_id=entity_id,
        action="detach_tag",
    )


async def move_to_project(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entity: Entity,
    entity_id: uuid.UUID,
    project_tag_id: uuid.UUID,
    only_from: OnlyFrom | None = None,
) -> bool:
    """Attach a project = MOVE. A project of another client re-points
    the entity at that client too, atomically; it is deliberately not an
    error, because "this work is now for that project" is the user's
    intent and the client merely follows the project. False when
    ``only_from`` no longer holds (see ``set_structural``)."""
    structural = await resolve_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=entity,
        project_tag_id=project_tag_id,
    )
    return await set_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=entity,
        entity_id=entity_id,
        structural=structural,
        only_from=only_from,
    )


async def set_client(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entity: Entity,
    entity_id: uuid.UUID,
    client_tag_id: uuid.UUID,
) -> None:
    """Re-point the entity at a client, keeping its project. A client
    that contradicts the attached project is refused with
    TAG_CLIENT_PROJECT_MISMATCH: the project is the truth, so that move
    is expressed by attaching a project of the wanted client instead."""
    current = await _current_structural(session, entity=entity, entity_id=entity_id)
    structural = await resolve_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=entity,
        project_tag_id=_pick(current, TagKind.project),
        client_tag_id=client_tag_id,
    )
    await set_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=entity,
        entity_id=entity_id,
        structural=structural,
    )


async def rebind_project_client(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    project_tag_id: uuid.UUID,
    client_tag_id: uuid.UUID,
) -> None:
    """Re-tag every task and note carrying ``project_tag_id`` onto
    ``client_tag_id``, set-based.

    The caller is ``taxonomy.reassign_project_client``, which has just
    re-pointed ``project_profile.client_tag_id``: invariant (c) is a
    property of the subgraph, not of the profile row, so the carriers
    must follow in the SAME transaction or the commit-time guard
    rejects the move. This lives here, not in taxonomy, because it
    writes structural junction rows and nothing outside this module may
    (see the module docstring); it is set-based rather than a loop over
    ``set_client`` because a project can hold thousands of tasks, and
    every carrier is by construction resolving to the same client, so
    there is nothing per-row to adjudicate.

    Deleting EVERY client row of a carrier (not only the previous
    client's) also repairs a carrier that had already drifted onto a
    third client. No blob changes perimeter, since the project is left
    untouched, but the blobs of every task and note re-tagged here carry
    their source's client tag, and it follows (ADR-0114). No
    ``actor_id``, and no audit row: the semantic operation is the
    caller's ``reassign_project_client``, which logs it once with the
    previous and the new client; one row per dependent task would
    drown the log for a bulk taxonomy edit.
    """
    org_clients = select(Tag.id).where(Tag.org_id == org_id, Tag.kind == TagKind.client)
    task_carrier = aliased(TaskTag, name="carrier")
    await session.execute(
        delete(TaskTag).where(
            TaskTag.task_id.in_(
                select(task_carrier.task_id).where(task_carrier.tag_id == project_tag_id)
            ),
            TaskTag.tag_id.in_(org_clients),
        )
    )
    note_carrier = aliased(NoteTag, name="carrier")
    # As ``set_structural`` does for one note: an index write that holds a note
    # (``note_title_search``) read its tags, and its blob is not there for the
    # sync below to re-tag until it commits. In id order, the order that
    # indexer takes several notes in. FOR NO KEY UPDATE: a part being written,
    # whose foreign key locks the note's key, does not wait.
    await session.execute(
        select(Note.id)
        .where(
            Note.id.in_(select(note_carrier.note_id).where(note_carrier.tag_id == project_tag_id))
        )
        .order_by(Note.id)
        .with_for_update(key_share=True)
    )
    await session.execute(
        delete(NoteTag).where(
            NoteTag.note_id.in_(
                select(note_carrier.note_id).where(note_carrier.tag_id == project_tag_id)
            ),
            NoteTag.tag_id.in_(org_clients),
        )
    )
    # Same ordering rule as ``set_structural``: the DELETE must reach
    # the DB before the INSERT, or a carrier momentarily holds two
    # clients.
    await session.flush()
    new_client = literal(client_tag_id, TaskTag.tag_id.type)
    await session.execute(
        insert(TaskTag).from_select(
            ["org_id", "task_id", "tag_id"],
            select(TaskTag.org_id, TaskTag.task_id, new_client).where(
                TaskTag.tag_id == project_tag_id
            ),
        )
    )
    await session.execute(
        insert(NoteTag).from_select(
            ["org_id", "note_id", "tag_id"],
            select(NoteTag.org_id, NoteTag.note_id, new_client).where(
                NoteTag.tag_id == project_tag_id
            ),
        )
    )
    await session.flush()
    from mycelium_core.services import note_search, task_search

    await task_search.sync_task_blob_tags(
        session, task_ids=select(TaskTag.task_id).where(TaskTag.tag_id == project_tag_id)
    )
    await note_search.sync_note_blob_tags(
        session, note_ids=select(NoteTag.note_id).where(NoteTag.tag_id == project_tag_id)
    )


async def clear_project(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, note_id: uuid.UUID
) -> None:
    """File a note in no project: drop its project, keep its client,
    re-file its blobs under no project (``project_id`` NULL). Who reads
    the note does not change. Notes only:
    a task without a project would be an orphan, which is why there is
    no task counterpart."""
    current = await _current_structural(session, entity="note", entity_id=note_id)
    if _pick(current, TagKind.project) is None:
        return
    client_tag_id = _pick(current, TagKind.client)
    if client_tag_id is None:
        # Pre-invariant data: a note whose client row is missing keeps a
        # client anyway (the workspace default) rather than becoming
        # clientless while we are here to fix it.
        client_tag_id = await taxonomy.ensure_default_client(
            session, org_id=org_id, actor_id=actor_id
        )
    await set_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="note",
        entity_id=note_id,
        structural=Structural(client_tag_id=client_tag_id, project_tag_id=None, generic_ids=()),
    )
