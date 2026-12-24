"""Inbound connectors: configuration, key lifecycle, and delivery (docs/adr/0086).

A connector is how an external system (a Zapier zap, a script) pushes notes and
tasks into a workspace with a bearer key of its own, ``mycelium_ck_``. The key
authenticates the connector, never a person: the connector writes AS its
``acting_user_id``, whose workspace role every write re-checks through the
ordinary note and task services, so it can do nothing that person could not do
and stops the day they leave.

Delivery is an upsert by ``(connector, external_ref)``. The external system
names the thing it is sending (a recording, a ticket); delivering the same
reference again:

- with the same payload replays the first answer (a retry after a lost reply);
- with a changed payload updates the note or task, but only if nobody edited it
  in Mycelium since the connector's last write. If somebody did, their edit is
  kept: a note gets the new content as an additional part, a task is left
  alone. Overwriting a person's edit because a source re-sent its copy would be
  a blind write;
- after the target was deleted in Mycelium, does nothing: a source re-sending
  its copy does not resurrect what a person removed.

The claim on the reference is the unique index of ``ingest_items``, taken in the
transaction of the write, so two concurrent deliveries of one reference produce
one note: the second waits on the index and then sees the first one's row.

A connector also carries two lists of generic tags (docs/adr/0092): ``default``
ones go on everything it creates, ``unplaced`` ones in addition when the
delivery named no project. A delivery may name generic tags of its own, by
name. All of them are applied when the note or task is created and never
again: removing ``inbox`` is how a person says an item was triaged, and a
re-delivery putting it back would undo that every time the source re-sends.

A connector with routing on queues each note it creates unplaced for the
router (``ingest_routing``, docs/adr/0107), which may move it out of the
fallback into a project the connector allows, after the delivery has answered.

What this does not do (each is a decision, recorded in docs/adr/0086): OAuth
(phase 3, docs/adr/0091), a per-connector rate limit, and an IP allowlist.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import keyed_secret, security_events
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, deadline
from mycelium_core.errors import ConflictError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.ingest_connector import (
    IngestConnector,
    IngestConnectorMode,
    IngestConnectorRouteProject,
    IngestConnectorTag,
    IngestConnectorTagRole,
    IngestItem,
    IngestKind,
    IngestOutcome,
    RoutingState,
    SyncInterval,
)
from mycelium_core.models.mcp_connection import McpConnection, McpConnectionStatus
from mycelium_core.models.membership import Role
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.tag import TAG_ACTIVE, Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.services import (
    audit,
    ingest_routing,
    note_parts,
    notes,
    tag_assignment,
    tasks,
)
from mycelium_core.services.rbac import require_role
from mycelium_core.sources import get_adapter

RAW_PREFIX = "mycelium_ck_"
_RAW_ENTROPY_BYTES = 32
_PUBLIC_ID_BYTES = 8
#: Domain separator under the shared pepper (see ``keyed_secret``).
_KEY_DOMAIN = b"ingest_connector.api_key.v1:"


def _generate_raw() -> str:
    return f"{RAW_PREFIX}{secrets.token_urlsafe(_RAW_ENTROPY_BYTES)}"


def is_ingest_key(raw: str) -> bool:
    return raw.startswith(RAW_PREFIX)


def _now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC)


# --- configuration -----------------------------------------------------------


def _normalize_kinds(kinds: Sequence[str]) -> list[str]:
    out: list[str] = []
    for k in kinds:
        try:
            kind = IngestKind(k)
        except ValueError:
            raise UnprocessableError(
                MessageCode.INGEST_KIND_NOT_ACCEPTED,
                kind=k,
                accepted=", ".join(sorted(m.value for m in IngestKind)),
            ) from None
        if kind.value not in out:
            out.append(kind.value)
    if not out:
        raise UnprocessableError(
            MessageCode.INGEST_KIND_NOT_ACCEPTED,
            kind="",
            accepted=", ".join(sorted(m.value for m in IngestKind)),
        )
    return sorted(out)


async def _resolve_expiry(session: AsyncSession, ttl_days: int | None) -> datetime.datetime:
    """Mandatory expiry, capped at the configured maximum, on the database's
    clock because ``authenticate_ingest_connector_key`` compares it there."""
    max_days = max(1, get_settings().ingest_key_max_lifetime_seconds // 86400)
    requested = ttl_days if (ttl_days is not None and ttl_days > 0) else max_days
    return await deadline(session, datetime.timedelta(days=min(requested, max_days)))


async def _validate_project(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, project_tag_id: uuid.UUID
) -> None:
    # Delegated to the one place that knows what a project is: a tag of the
    # wrong kind is refused there with the field named.
    await tag_assignment.resolve_structural(
        session, org_id=org_id, actor_id=actor_id, entity="note", project_tag_id=project_tag_id
    )


#: Per list. A connector's tags say what its items are and where they wait;
#: a list longer than this is a vocabulary, which belongs in the source's
#: own tags field, delivery by delivery.
MAX_CONNECTOR_TAGS = 20


def _dedupe(ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    return list(dict.fromkeys(ids))


async def _validate_generic_tags(
    session: AsyncSession, *, org_id: uuid.UUID, tag_ids: Sequence[uuid.UUID]
) -> list[uuid.UUID]:
    """The ids, deduped, if each is a generic tag of the workspace. A project
    or a client is refused, not ignored: it has its own field, and here it
    would place items without the project rule."""
    ids = _dedupe(tag_ids)
    if len(ids) > MAX_CONNECTOR_TAGS:
        raise UnprocessableError(
            MessageCode.INGEST_CONNECTOR_TOO_MANY_TAGS, limit=MAX_CONNECTOR_TAGS
        )
    if not ids:
        return ids
    rows = await session.execute(
        select(Tag.id, Tag.kind).where(Tag.org_id == org_id, Tag.id.in_(ids))
    )
    kinds: dict[uuid.UUID, TagKind] = {tag_id: kind for tag_id, kind in rows}
    for tag_id in ids:
        if kinds.get(tag_id) is not TagKind.generic:
            raise UnprocessableError(
                MessageCode.INGEST_CONNECTOR_TAG_NOT_GENERIC, tag_id=str(tag_id)
            )
    return ids


async def _replace_tags(
    session: AsyncSession,
    *,
    connector: IngestConnector,
    role: IngestConnectorTagRole,
    tag_ids: Sequence[uuid.UUID],
) -> None:
    await session.execute(
        delete(IngestConnectorTag).where(
            IngestConnectorTag.connector_id == connector.id,
            IngestConnectorTag.role == role.value,
        )
    )
    session.add_all(
        IngestConnectorTag(
            org_id=connector.org_id, connector_id=connector.id, role=role.value, tag_id=t
        )
        for t in tag_ids
    )
    await session.flush()


@dataclass(frozen=True, slots=True)
class ConnectorTags:
    default: tuple[uuid.UUID, ...] = ()
    unplaced: tuple[uuid.UUID, ...] = ()


async def tags_of(
    session: AsyncSession, connector_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, ConnectorTags]:
    """Each connector's two lists, ordered by tag name. A connector with no
    tags is absent from the map: ``ConnectorTags()`` is its value."""
    if not connector_ids:
        return {}
    rows = (
        await session.execute(
            select(IngestConnectorTag.connector_id, IngestConnectorTag.role, Tag.id)
            .join(Tag, Tag.id == IngestConnectorTag.tag_id)
            .where(IngestConnectorTag.connector_id.in_(connector_ids))
            .order_by(Tag.name, Tag.id)
        )
    ).all()
    lists: dict[uuid.UUID, dict[str, list[uuid.UUID]]] = {}
    for connector_id, role, tag_id in rows:
        lists.setdefault(connector_id, {}).setdefault(role, []).append(tag_id)
    return {
        cid: ConnectorTags(
            default=tuple(by_role.get(IngestConnectorTagRole.default.value, ())),
            unplaced=tuple(by_role.get(IngestConnectorTagRole.unplaced.value, ())),
        )
        for cid, by_role in lists.items()
    }


#: The projects one connector may route into (docs/adr/0107). A connector
#: that could route anywhere would not need the list; the bound keeps it a
#: choice somebody made, project by project.
MAX_ROUTE_PROJECTS = 50


async def _validate_route_projects(
    session: AsyncSession, *, org_id: uuid.UUID, tag_ids: Sequence[uuid.UUID]
) -> list[uuid.UUID]:
    """The ids, deduped, if each is an active project of the workspace. An
    archived project is refused here and skipped by the router
    (``ingest_routing``), so archiving one later stops it receiving notes
    without anybody editing the list."""
    ids = _dedupe(tag_ids)
    if len(ids) > MAX_ROUTE_PROJECTS:
        raise UnprocessableError(MessageCode.INGEST_TOO_MANY_ROUTES, limit=MAX_ROUTE_PROJECTS)
    if not ids:
        return ids
    rows = await session.execute(
        select(Tag.id, Tag.kind, Tag.status).where(Tag.org_id == org_id, Tag.id.in_(ids))
    )
    found: dict[uuid.UUID, tuple[TagKind, str]] = {
        tag_id: (kind, status) for tag_id, kind, status in rows
    }
    for tag_id in ids:
        if found.get(tag_id) != (TagKind.project, TAG_ACTIVE):
            raise UnprocessableError(MessageCode.INGEST_ROUTE_NOT_PROJECT, tag_id=str(tag_id))
    return ids


async def route_projects_of(
    session: AsyncSession, connector_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Each connector's allowed projects, ordered by name. A connector with
    none is absent from the map."""
    if not connector_ids:
        return {}
    rows = (
        await session.execute(
            select(IngestConnectorRouteProject.connector_id, Tag.id)
            .join(Tag, Tag.id == IngestConnectorRouteProject.project_tag_id)
            .where(IngestConnectorRouteProject.connector_id.in_(connector_ids))
            .order_by(Tag.name, Tag.id)
        )
    ).all()
    out: dict[uuid.UUID, list[uuid.UUID]] = {}
    for connector_id, tag_id in rows:
        out.setdefault(connector_id, []).append(tag_id)
    return out


@dataclass(frozen=True, slots=True)
class MintResult:
    connector: IngestConnector
    #: The raw key. Returned exactly once, at create and at rotate.
    raw: str


async def create(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    source: str,
    accepted_kinds: Sequence[str] = (IngestKind.note.value,),
    default_project_tag_id: uuid.UUID | None = None,
    ttl_days: int | None = None,
    default_tag_ids: Sequence[uuid.UUID] = (),
    unplaced_tag_ids: Sequence[uuid.UUID] = (),
) -> MintResult:
    """A member creates a connector that writes as themselves. Owner is not
    required: the connector can do nothing its creator cannot already do."""
    await require_role(session, org_id, actor_id, Role.member)
    kinds = _normalize_kinds(accepted_kinds)
    if default_project_tag_id is not None:
        await _validate_project(
            session, org_id=org_id, actor_id=actor_id, project_tag_id=default_project_tag_id
        )
    default_tags = await _validate_generic_tags(session, org_id=org_id, tag_ids=default_tag_ids)
    unplaced_tags = await _validate_generic_tags(session, org_id=org_id, tag_ids=unplaced_tag_ids)
    raw = _generate_raw()
    row = IngestConnector(
        org_id=org_id,
        created_by=actor_id,
        acting_user_id=actor_id,
        name=name,
        source=source,
        accepted_kinds=kinds,
        default_project_tag_id=default_project_tag_id,
        mode=IngestConnectorMode.push.value,
        key_public_id=secrets.token_hex(_PUBLIC_ID_BYTES),
        key_hash=keyed_secret.digest(raw, domain=_KEY_DOMAIN),
        expires_at=await _resolve_expiry(session, ttl_days),
    )
    session.add(row)
    await session.flush()
    await _replace_tags(
        session, connector=row, role=IngestConnectorTagRole.default, tag_ids=default_tags
    )
    await _replace_tags(
        session, connector=row, role=IngestConnectorTagRole.unplaced, tag_ids=unplaced_tags
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="ingest_connector",
        entity_id=row.id,
        action="create",
        diff={
            "name": name,
            "source": source,
            "accepted_kinds": kinds,
            "default_project_tag_id": str(default_project_tag_id)
            if default_project_tag_id
            else None,
            "default_tag_ids": [str(t) for t in default_tags],
            "unplaced_tag_ids": [str(t) for t in unplaced_tags],
        },
    )
    return MintResult(connector=row, raw=raw)


_TAKEOVER_INDEX = "uq_ingest_connectors_live_takeover"


async def _refuse_second_taker(
    session: AsyncSession, *, org_id: uuid.UUID, replaced_id: uuid.UUID
) -> None:
    """409 when a live pull connector already takes ``replaced_id`` over: two
    would each bind the same delivered notes and both read them as theirs.
    The database holds the same rule (migration 0058); this names the taker."""
    taker = (
        await session.execute(
            select(IngestConnector.name).where(
                IngestConnector.org_id == org_id,
                IngestConnector.takes_over_connector_id == replaced_id,
                IngestConnector.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if taker is not None:
        raise ConflictError(MessageCode.INGEST_TAKEOVER_TAKEN, name=taker)


async def create_pull(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    adapter: str,
    mcp_connection_id: uuid.UUID,
    sync_interval: SyncInterval,
    default_project_tag_id: uuid.UUID | None = None,
    default_tag_ids: Sequence[uuid.UUID] = (),
    unplaced_tag_ids: Sequence[uuid.UUID] = (),
    takes_over_connector_id: uuid.UUID | None = None,
    type_from_speakers: bool = True,
) -> IngestConnector:
    """A member creates a connector that reads, through ``adapter``, from an
    external source they connected (docs/adr/0097). It has no key: nobody
    delivers to it. It writes as its creator, the connection's owner; the
    connection is read under their own session, so a connection that is
    someone else's is not found.

    ``takes_over_connector_id`` names a push connector of the creator's that
    has been delivering the same source (a zap): the sync binds what it
    delivered to the recordings before writing anything, so nothing arrives
    twice (decision 9). It must write as the same person, because the notes
    it delivered become this connector's to update."""
    await require_role(session, org_id, actor_id, Role.member)
    if get_adapter(adapter) is None:
        raise UnprocessableError(MessageCode.INGEST_ADAPTER_UNKNOWN, adapter=adapter)
    conn = (
        await session.execute(
            select(McpConnection).where(
                McpConnection.id == mcp_connection_id,
                McpConnection.org_id == org_id,
                McpConnection.owner_user_id == actor_id,
            )
        )
    ).scalar_one_or_none()
    if conn is None or conn.status is not McpConnectionStatus.active:
        raise UnprocessableError(MessageCode.INGEST_SOURCE_NOT_ACTIVE)
    if default_project_tag_id is not None:
        await _validate_project(
            session, org_id=org_id, actor_id=actor_id, project_tag_id=default_project_tag_id
        )
    if takes_over_connector_id is not None:
        replaced = (
            await session.execute(
                select(IngestConnector).where(
                    IngestConnector.id == takes_over_connector_id,
                    IngestConnector.org_id == org_id,
                )
            )
        ).scalar_one_or_none()
        if (
            replaced is None
            or replaced.mode != IngestConnectorMode.push.value
            or replaced.revoked_at is not None
            or replaced.acting_user_id != actor_id
            or IngestKind.note.value not in replaced.accepted_kinds
        ):
            raise UnprocessableError(MessageCode.INGEST_TAKEOVER_INVALID)
        await _refuse_second_taker(session, org_id=org_id, replaced_id=takes_over_connector_id)
    default_tags = await _validate_generic_tags(session, org_id=org_id, tag_ids=default_tag_ids)
    unplaced_tags = await _validate_generic_tags(session, org_id=org_id, tag_ids=unplaced_tag_ids)
    interval = SyncInterval(sync_interval)
    row = IngestConnector(
        org_id=org_id,
        created_by=actor_id,
        acting_user_id=actor_id,
        name=name,
        source=adapter,
        accepted_kinds=[IngestKind.note.value],
        default_project_tag_id=default_project_tag_id,
        mode=IngestConnectorMode.pull.value,
        adapter=adapter,
        mcp_connection_id=conn.id,
        sync_interval=interval.value,
        takes_over_connector_id=takes_over_connector_id,
        type_from_speakers=type_from_speakers,
        # The first read happens now, whatever the interval: a person who
        # just connected a source expects to see it arrive.
        sync_requested_at=_now(),
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError as exc:
        # Two creations racing past the check above: the partial unique
        # index decides, and the loser gets the same answer as a late one.
        if takes_over_connector_id is None or _TAKEOVER_INDEX not in str(exc.orig):
            raise
        await _refuse_second_taker(session, org_id=org_id, replaced_id=takes_over_connector_id)
        raise
    await _replace_tags(
        session, connector=row, role=IngestConnectorTagRole.default, tag_ids=default_tags
    )
    await _replace_tags(
        session, connector=row, role=IngestConnectorTagRole.unplaced, tag_ids=unplaced_tags
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="ingest_connector",
        entity_id=row.id,
        action="create",
        diff={
            "name": name,
            "mode": row.mode,
            "adapter": adapter,
            "mcp_connection_id": str(conn.id),
            "sync_interval": interval.value,
            "type_from_speakers": type_from_speakers,
            "default_project_tag_id": str(default_project_tag_id)
            if default_project_tag_id
            else None,
            "default_tag_ids": [str(t) for t in default_tags],
            "unplaced_tag_ids": [str(t) for t in unplaced_tags],
        },
    )
    return row


async def list_connectors(session: AsyncSession, *, org_id: uuid.UUID) -> list[IngestConnector]:
    stmt = (
        select(IngestConnector)
        .where(IngestConnector.org_id == org_id)
        .order_by(IngestConnector.created_at.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_manageable(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, connector_id: uuid.UUID
) -> IngestConnector:
    """The connector, if ``actor_id`` may manage it: the person it writes as,
    or a workspace owner. Anyone else is told it does not exist."""
    role = await require_role(session, org_id, actor_id, Role.member)
    row = (
        await session.execute(
            select(IngestConnector).where(
                IngestConnector.id == connector_id, IngestConnector.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None or (row.acting_user_id != actor_id and role is not Role.owner):
        raise NotFoundError(MessageCode.INGEST_CONNECTOR_NOT_FOUND)
    return row


#: ``update``'s marker for "leave the default project as it is", distinct
#: from ``None``, which clears it.
UNCHANGED: Any = object()


async def update(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connector_id: uuid.UUID,
    expected_version: int,
    name: str | None = None,
    source: str | None = None,
    accepted_kinds: Sequence[str] | None = None,
    default_project_tag_id: uuid.UUID | None = UNCHANGED,
    default_tag_ids: Sequence[uuid.UUID] | None = None,
    unplaced_tag_ids: Sequence[uuid.UUID] | None = None,
    sync_interval: SyncInterval | None = None,
    type_from_speakers: bool | None = None,
    routing_enabled: bool | None = None,
    route_project_ids: Sequence[uuid.UUID] | None = None,
) -> IngestConnector:
    """Edit the configuration. ``default_project_tag_id=None`` clears it;
    omitting it leaves it. A tag list replaces the stored one whole (``[]``
    empties it); ``None`` leaves it. Items already created keep their tags.
    A stale ``expected_version`` is refused with the current one, so the
    caller re-reads instead of overwriting."""
    row = await get_manageable(session, org_id=org_id, actor_id=actor_id, connector_id=connector_id)
    if row.version != expected_version:
        raise ConflictError(MessageCode.CONFLICT_STALE_VERSION, current_version=int(row.version))
    diff: dict[str, Any] = {}
    if name is not None:
        row.name = name
        diff["name"] = name
    if source is not None:
        row.source = source
        diff["source"] = source
    if accepted_kinds is not None:
        kinds = _normalize_kinds(accepted_kinds)
        if row.mode == IngestConnectorMode.pull.value and kinds != [IngestKind.note.value]:
            # A source adapter produces recordings, which become notes.
            raise UnprocessableError(MessageCode.INGEST_PULL_NOTES_ONLY)
        row.accepted_kinds = kinds
        diff["accepted_kinds"] = row.accepted_kinds
    if sync_interval is not None:
        if row.mode != IngestConnectorMode.pull.value:
            raise UnprocessableError(MessageCode.INGEST_CONNECTOR_NOT_PULL)
        row.sync_interval = SyncInterval(sync_interval).value
        row.next_sync_at = next_sync_after(_now(), SyncInterval(sync_interval))
        diff["sync_interval"] = row.sync_interval
    if type_from_speakers is not None:
        if row.mode != IngestConnectorMode.pull.value:
            raise UnprocessableError(MessageCode.INGEST_CONNECTOR_NOT_PULL)
        row.type_from_speakers = type_from_speakers
        diff["type_from_speakers"] = type_from_speakers
    if default_project_tag_id is not UNCHANGED:
        if default_project_tag_id is not None:
            await _validate_project(
                session, org_id=org_id, actor_id=actor_id, project_tag_id=default_project_tag_id
            )
        row.default_project_tag_id = default_project_tag_id
        diff["default_project_tag_id"] = (
            str(default_project_tag_id) if default_project_tag_id else None
        )
    if routing_enabled is not None:
        row.routing_enabled = routing_enabled
        diff["routing_enabled"] = routing_enabled
    if route_project_ids is not None:
        ids = await _validate_route_projects(session, org_id=org_id, tag_ids=route_project_ids)
        await session.execute(
            delete(IngestConnectorRouteProject).where(
                IngestConnectorRouteProject.connector_id == row.id
            )
        )
        session.add_all(
            IngestConnectorRouteProject(org_id=org_id, connector_id=row.id, project_tag_id=t)
            for t in ids
        )
        await session.flush()
        diff["route_project_ids"] = [str(t) for t in ids]
    for role, requested in (
        (IngestConnectorTagRole.default, default_tag_ids),
        (IngestConnectorTagRole.unplaced, unplaced_tag_ids),
    ):
        if requested is None:
            continue
        ids = await _validate_generic_tags(session, org_id=org_id, tag_ids=requested)
        await _replace_tags(session, connector=row, role=role, tag_ids=ids)
        diff[f"{role.value}_tag_ids"] = [str(t) for t in ids]
    row.version += 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="ingest_connector",
        entity_id=row.id,
        action="update",
        diff=diff,
    )
    return row


async def rotate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connector_id: uuid.UUID,
    grace_seconds: int | None = None,
) -> MintResult:
    """A new key; the old one keeps working for ``grace_seconds`` (clamped to
    the configured ceiling, 0 = it dies now) so the sender can be updated."""
    row = await get_manageable(session, org_id=org_id, actor_id=actor_id, connector_id=connector_id)
    if row.revoked_at is not None:
        raise ConflictError(MessageCode.INGEST_CONNECTOR_REVOKED)
    if row.mode != IngestConnectorMode.push.value:
        # A pull connector has no key: Mycelium reads, nobody delivers.
        raise UnprocessableError(MessageCode.INGEST_CONNECTOR_NOT_PUSH)
    settings = get_settings()
    requested = (
        grace_seconds if grace_seconds is not None else settings.ingest_key_rotation_grace_seconds
    )
    grace = max(0, min(requested, settings.ingest_key_rotation_grace_max_seconds))
    if grace > 0:
        row.previous_key_hash = row.key_hash
        row.previous_key_expires_at = await deadline(session, datetime.timedelta(seconds=grace))
    else:
        row.previous_key_hash = None
        row.previous_key_expires_at = None
    row.previous_key_last_used_at = None
    raw = _generate_raw()
    row.key_hash = keyed_secret.digest(raw, domain=_KEY_DOMAIN)
    row.rotated_at = _now()
    row.version += 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="ingest_connector",
        entity_id=row.id,
        action="rotate",
        diff={"grace_seconds": grace},
    )
    return MintResult(connector=row, raw=raw)


async def revoke(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connector_id: uuid.UUID,
) -> IngestConnector:
    """Both keys stop at once. The notes and tasks it delivered stay."""
    row = await get_manageable(session, org_id=org_id, actor_id=actor_id, connector_id=connector_id)
    if row.revoked_at is None:
        row.revoked_at = _now()
        row.version += 1
        await session.flush()
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="ingest_connector",
            entity_id=row.id,
            action="revoke",
        )
    return row


async def delete_revoked(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connector_id: uuid.UUID,
) -> None:
    """Delete a revoked connector, so it does not stay as a dead row.

    Only a revoked one: deleting is the second step after "nothing reaches
    it any more", never a shortcut around it. Its items, tags and OAuth
    grants go with it (the foreign keys cascade). The notes and tasks it
    delivered stay: they are the person's.

    A pull connector that took it over keeps running and keeps every
    recording it already bound, which are its own items. Its takeover ends
    (``takes_over_connector_id`` is set to null by the foreign key): what the
    deleted connector delivered and no recording was bound to can no longer
    be bound, because the record of what was delivered as what is gone. The
    web app says how many before asking. Deletion is not refused for it: a
    delivery whose recording is gone from the source never binds, and a
    refusal would leave a row the person could never remove.
    """
    row = await get_manageable(session, org_id=org_id, actor_id=actor_id, connector_id=connector_id)
    if row.revoked_at is None:
        raise ConflictError(MessageCode.INGEST_CONNECTOR_NOT_REVOKED)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="ingest_connector",
        entity_id=row.id,
        action="delete",
        diff={"name": row.name, "mode": row.mode, "source": row.source},
    )
    # One statement: the database cascades the items, tags and grants, and
    # sets a takeover pointing here to null.
    await session.execute(delete(IngestConnector).where(IngestConnector.id == row.id))
    session.expunge(row)


# --- authentication ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AuthenticatedConnector:
    connector_id: uuid.UUID
    org_id: uuid.UUID
    acting_user_id: uuid.UUID
    matched_previous: bool = False
    matched_previous_pepper: bool = False


async def authenticate(raw: str, *, client_ip: str | None = None) -> AuthenticatedConnector | None:
    """Resolve a raw key to its connector, or ``None`` when it is unknown,
    revoked, expired or outside its grace window. The verifier runs as a
    SECURITY DEFINER function because the tenant is not known until the key
    is found. Every refusal is one security event and one shape, so the
    endpoint is not an oracle for which of the reasons applied."""
    if not is_ingest_key(raw):
        return None
    async with admin_session() as session:
        for candidate, under_previous_pepper in keyed_secret.candidate_digests(
            raw, domain=_KEY_DOMAIN
        ):
            row = (
                await session.execute(
                    text(
                        "SELECT out_connector_id, out_org_id, out_acting_user_id, "
                        "out_matched_previous FROM authenticate_ingest_connector_key(:h)"
                    ),
                    {"h": candidate},
                )
            ).first()
            if row is not None and row[0] is not None:
                principal = AuthenticatedConnector(
                    connector_id=row[0],
                    org_id=row[1],
                    acting_user_id=row[2],
                    matched_previous=bool(row[3]),
                    matched_previous_pepper=under_previous_pepper,
                )
                if principal.matched_previous:
                    security_events.emit(
                        "ingest_key.grace_secret_used",
                        connector_id=str(principal.connector_id),
                        org_id=str(principal.org_id),
                        ip=client_ip,
                    )
                return principal
    security_events.emit("ingest_key.auth_failed", ip=client_ip)
    return None


# --- delivery ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TaskFields:
    due_date: datetime.date | datetime.datetime | None = None
    importance: int | None = None
    urgency: int | None = None


@dataclass(frozen=True, slots=True)
class Delivery:
    kind: IngestKind
    external_ref: str
    title: str | None
    #: The note body, or the task description.
    text: str | None
    #: A project tag id; None means the connector's default.
    project_tag_id: uuid.UUID | None = None
    task: TaskFields = field(default_factory=TaskFields)
    #: What the note is (a recording is ``voice``). None: ``text`` when the
    #: note is created, and whatever it already is afterwards.
    note_kind: NoteKind | None = None
    #: Names of generic tags of the workspace, applied when the item is
    #: created and never after. Not in the digest: a re-delivery that only
    #: adds a tag changes nothing, so it replays instead of rewriting.
    tags: tuple[str, ...] = ()

    def digest(self) -> bytes:
        """Stable over semantically equal payloads: key order and the
        representation of dates do not change it."""
        payload = {
            "kind": self.kind.value,
            "title": self.title,
            "text": self.text,
            "project_tag_id": str(self.project_tag_id) if self.project_tag_id else None,
            "due_date": self.task.due_date.isoformat() if self.task.due_date else None,
            "importance": self.task.importance,
            "urgency": self.task.urgency,
        }
        # Only when stated: every item stored before the field existed has
        # the digest of a payload without it, and an identical re-delivery
        # must still replay instead of rewriting its note.
        if self.note_kind is not None:
            payload["note_kind"] = self.note_kind.value
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).digest()


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    item_id: uuid.UUID
    kind: IngestKind
    external_ref: str
    target_id: uuid.UUID | None
    outcome: IngestOutcome
    project_tag_id: uuid.UUID | None
    #: Where the item stands with the router now (docs/adr/0107); None when
    #: nobody asked to route it. Read from the item on every answer, never
    #: from the stored snapshot, so a replay says what happened since.
    routing_state: RoutingState | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "item_id": str(self.item_id),
            "kind": self.kind.value,
            "external_ref": self.external_ref,
            "target_id": str(self.target_id) if self.target_id else None,
            "outcome": self.outcome.value,
            "project_tag_id": str(self.project_tag_id) if self.project_tag_id else None,
        }

    @classmethod
    def from_snapshot(cls, snap: dict[str, Any]) -> DeliveryResult:
        return cls(
            item_id=uuid.UUID(snap["item_id"]),
            kind=IngestKind(snap["kind"]),
            external_ref=snap["external_ref"],
            target_id=uuid.UUID(snap["target_id"]) if snap.get("target_id") else None,
            outcome=IngestOutcome(snap["outcome"]),
            project_tag_id=uuid.UUID(snap["project_tag_id"])
            if snap.get("project_tag_id")
            else None,
        )


async def load_connector(
    session: AsyncSession, *, principal: AuthenticatedConnector
) -> IngestConnector:
    row = (
        await session.execute(
            select(IngestConnector).where(
                IngestConnector.id == principal.connector_id,
                IngestConnector.org_id == principal.org_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        # Revoked or deleted between the verifier and this read.
        raise NotFoundError(MessageCode.INGEST_CONNECTOR_NOT_FOUND)
    return row


async def deliver(
    session: AsyncSession, *, connector: IngestConnector, delivery: Delivery
) -> DeliveryResult:
    """Apply one delivery. Runs in a tenant session whose actor is the
    connector's ``acting_user_id`` and whose actor kind is ``ingest_connector``.
    Revisions are written on the ``api`` channel: the actor kind, not the
    channel, is what says a connector wrote them."""
    if delivery.kind.value not in connector.accepted_kinds:
        raise UnprocessableError(
            MessageCode.INGEST_KIND_NOT_ACCEPTED,
            kind=delivery.kind.value,
            accepted=", ".join(connector.accepted_kinds),
        )
    org_id = connector.org_id
    actor_id = connector.acting_user_id
    digest = delivery.digest()
    # Resolved on every delivery, not only the first: a name that matches no
    # tag is the sender's mistake whatever the reference's state, and saying
    # so only on creation would let it pass unnoticed until the next item.
    named_tags = await _resolve_tag_names(session, org_id=org_id, names=delivery.tags)

    # The claim. ON CONFLICT DO NOTHING on the unique index: a concurrent
    # delivery of the same reference blocks here until the first commits,
    # then finds its row below instead of creating a second target.
    claimed_id = (
        await session.execute(
            pg_insert(IngestItem)
            .values(
                id=uuid.uuid4(),
                org_id=org_id,
                connector_id=connector.id,
                external_ref=delivery.external_ref,
                kind=delivery.kind.value,
                payload_sha256=digest,
                last_outcome=IngestOutcome.created.value,
                response_snapshot={},
            )
            .on_conflict_do_nothing(index_elements=["connector_id", "external_ref"])
            .returning(IngestItem.id)
        )
    ).scalar_one_or_none()
    item = (
        await session.execute(
            select(IngestItem)
            .where(IngestItem.connector_id == connector.id)
            .where(IngestItem.external_ref == delivery.external_ref)
            .with_for_update()
        )
    ).scalar_one()

    if claimed_id is not None:
        created = await _create_target(
            session,
            connector=connector,
            item=item,
            delivery=delivery,
            actor_id=actor_id,
            named_tags=named_tags,
        )
        return _with_routing(created, item)

    if item.kind != delivery.kind.value:
        raise UnprocessableError(
            MessageCode.INGEST_REF_KIND_MISMATCH,
            external_ref=delivery.external_ref,
            existing=item.kind,
            kind=delivery.kind.value,
        )
    if item.last_outcome == IngestOutcome.erased.value:
        # A tombstone (docs/adr/0106): the note was erased, and the row keeps
        # nothing of it. Nothing is written back, not even this payload's
        # fingerprint.
        return DeliveryResult(
            item_id=item.id,
            kind=delivery.kind,
            external_ref=delivery.external_ref,
            target_id=None,
            outcome=IngestOutcome.erased,
            project_tag_id=None,
        )
    if item.payload_sha256 == digest and item.response_snapshot:
        replayed = DeliveryResult.from_snapshot(item.response_snapshot)
        return _with_routing(replace(replayed, outcome=IngestOutcome.unchanged), item)
    changed = await _apply_changed(
        session, connector=connector, item=item, delivery=delivery, actor_id=actor_id
    )
    return _with_routing(changed, item)


def _with_routing(result: DeliveryResult, item: IngestItem) -> DeliveryResult:
    state = RoutingState(item.routing_state) if item.routing_state else None
    return replace(result, routing_state=state)


def _project_for(connector: IngestConnector, delivery: Delivery) -> uuid.UUID | None:
    return delivery.project_tag_id or connector.default_project_tag_id


async def _resolve_tag_names(
    session: AsyncSession, *, org_id: uuid.UUID, names: Sequence[str]
) -> list[uuid.UUID]:
    """Generic tags by exact name, in the order named. An unknown name is
    refused with the name: a connector does not grow the vocabulary, because
    nobody reviews what an automation's typo would add to it."""
    wanted = list(dict.fromkeys(names))
    if not wanted:
        return []
    rows = await session.execute(
        select(Tag.name, Tag.id).where(
            Tag.org_id == org_id, Tag.kind == TagKind.generic, Tag.name.in_(wanted)
        )
    )
    found: dict[str, uuid.UUID] = {name: tag_id for name, tag_id in rows}
    for name in wanted:
        if name not in found:
            raise UnprocessableError(MessageCode.INGEST_TAG_UNKNOWN, name=name)
    return [found[n] for n in wanted]


async def _tags_at_creation(
    session: AsyncSession,
    *,
    connector: IngestConnector,
    delivery: Delivery,
    named_tags: Sequence[uuid.UUID],
) -> list[uuid.UUID]:
    lists = (await tags_of(session, [connector.id])).get(connector.id, ConnectorTags())
    unplaced = lists.unplaced if delivery.project_tag_id is None else ()
    return _dedupe([*lists.default, *unplaced, *named_tags])


async def tags_for_new_item(
    session: AsyncSession, *, connector: IngestConnector, placed: bool
) -> list[uuid.UUID]:
    """The connector's tags for an item it creates now: the ``default`` list,
    and the ``unplaced`` list too when nothing placed the item in a project.
    The pull sync applies them the way a delivery does."""
    lists = (await tags_of(session, [connector.id])).get(connector.id, ConnectorTags())
    return _dedupe([*lists.default, *(() if placed else lists.unplaced)])


#: How long after a read each interval reads again. ``manual`` is absent: it
#: reads only on request.
_INTERVAL_PERIOD: dict[SyncInterval, datetime.timedelta] = {
    SyncInterval.every_15m: datetime.timedelta(minutes=15),
    SyncInterval.every_30m: datetime.timedelta(minutes=30),
    SyncInterval.hourly: datetime.timedelta(hours=1),
    SyncInterval.every_3h: datetime.timedelta(hours=3),
    SyncInterval.every_6h: datetime.timedelta(hours=6),
    SyncInterval.every_12h: datetime.timedelta(hours=12),
    SyncInterval.daily: datetime.timedelta(days=1),
}


def next_sync_after(now: datetime.datetime, interval: SyncInterval) -> datetime.datetime | None:
    """When a pull connector reads its source on its own next. None: only on
    request."""
    period = _INTERVAL_PERIOD.get(interval)
    return now + period if period is not None else None


async def _record(
    session: AsyncSession,
    *,
    item: IngestItem,
    delivery: Delivery,
    target_id: uuid.UUID | None,
    target_version: int | None,
    outcome: IngestOutcome,
    project_tag_id: uuid.UUID | None,
) -> DeliveryResult:
    result = DeliveryResult(
        item_id=item.id,
        kind=delivery.kind,
        external_ref=delivery.external_ref,
        target_id=target_id,
        outcome=outcome,
        project_tag_id=project_tag_id,
    )
    item.payload_sha256 = delivery.digest()
    item.target_version = target_version
    item.last_outcome = outcome.value
    item.response_snapshot = result.snapshot()
    item.version += 1
    await session.flush()
    return result


async def _create_target(
    session: AsyncSession,
    *,
    connector: IngestConnector,
    item: IngestItem,
    delivery: Delivery,
    actor_id: uuid.UUID,
    named_tags: Sequence[uuid.UUID],
) -> DeliveryResult:
    project = _project_for(connector, delivery)
    tag_ids = await _tags_at_creation(
        session, connector=connector, delivery=delivery, named_tags=named_tags
    )
    if delivery.kind is IngestKind.note:
        note = await notes.create_note(
            session,
            org_id=connector.org_id,
            actor_id=actor_id,
            kind=delivery.note_kind or NoteKind.text,
            title=delivery.title,
            text=delivery.text,
            project_id=project,
            channel="api",
        )
        for tag_id in tag_ids:
            # on_create: tagging at birth is part of the creation, which is
            # audited once, as for a task's tags.
            await tag_assignment.attach_generic(
                session,
                org_id=connector.org_id,
                actor_id=actor_id,
                entity="note",
                entity_id=note.id,
                tag_id=tag_id,
                on_create=True,
            )
        item.note_id = note.id
        target_id, version = note.id, int(note.version)
        if connector.routing_enabled and delivery.project_tag_id is None:
            # The sender did not place it: the router may (docs/adr/0107).
            ingest_routing.enqueue(item, fallback_project_id=project)
    else:
        task = await tasks.create_task(
            session,
            org_id=connector.org_id,
            actor_id=actor_id,
            title=delivery.title or delivery.external_ref,
            description=delivery.text,
            importance=delivery.task.importance or 4,
            urgency=delivery.task.urgency or 4,
            due_date=delivery.task.due_date,
            tag_ids=(*((project,) if project else ()), *tag_ids),
        )
        item.task_id = task.id
        target_id, version = task.id, int(task.version)
    return await _record(
        session,
        item=item,
        delivery=delivery,
        target_id=target_id,
        target_version=version,
        outcome=IngestOutcome.created,
        project_tag_id=project,
    )


async def _apply_changed(
    session: AsyncSession,
    *,
    connector: IngestConnector,
    item: IngestItem,
    delivery: Delivery,
    actor_id: uuid.UUID,
) -> DeliveryResult:
    previous = (
        DeliveryResult.from_snapshot(item.response_snapshot) if item.response_snapshot else None
    )
    project = previous.project_tag_id if previous else None
    org_id = connector.org_id

    if delivery.kind is IngestKind.note:
        note = (
            (
                await session.execute(select(Note).where(Note.id == item.note_id))
            ).scalar_one_or_none()
            if item.note_id
            else None
        )
        if (
            note is not None
            and delivery.note_kind is not None
            and note.kind is not delivery.note_kind
        ):
            # A note's kind is fixed when it is created, here as everywhere
            # in Mycelium. Refused rather than ignored: a sender that maps a
            # recording onto a text would otherwise never be told.
            raise UnprocessableError(
                MessageCode.INGEST_NOTE_KIND_MISMATCH,
                external_ref=delivery.external_ref,
                existing=note.kind.value,
                kind=delivery.note_kind.value,
            )
        if note is None or note.deleted_at is not None:
            return await _record(
                session,
                item=item,
                delivery=delivery,
                target_id=None,
                target_version=item.target_version,
                outcome=IngestOutcome.target_deleted,
                project_tag_id=project,
            )
        if item.target_version is not None and int(note.version) == item.target_version:
            new_version = await notes.update_note(
                session,
                org_id=org_id,
                actor_id=actor_id,
                note_id=note.id,
                expected_version=int(note.version),
                title=delivery.title,
                text=delivery.text,
                channel="api",
            )
            return await _record(
                session,
                item=item,
                delivery=delivery,
                target_id=note.id,
                target_version=int(new_version),
                outcome=IngestOutcome.updated,
                project_tag_id=project,
            )
        if delivery.text:
            await note_parts.create_part(
                session,
                org_id=org_id,
                actor_id=actor_id,
                note_id=note.id,
                body=delivery.text,
                title=delivery.title,
            )
        # target_version stays where the connector last wrote it: the note
        # is still somebody else's since then, so the next change appends too.
        return await _record(
            session,
            item=item,
            delivery=delivery,
            target_id=note.id,
            target_version=item.target_version,
            outcome=IngestOutcome.kept_local_edits,
            project_tag_id=project,
        )

    task = (
        (await session.execute(select(Task).where(Task.id == item.task_id))).scalar_one_or_none()
        if item.task_id
        else None
    )
    if task is None or task.deleted_at is not None:
        return await _record(
            session,
            item=item,
            delivery=delivery,
            target_id=None,
            target_version=item.target_version,
            outcome=IngestOutcome.target_deleted,
            project_tag_id=project,
        )
    if item.target_version is not None and int(task.version) == item.target_version:
        values: dict[str, Any] = {"description": delivery.text}
        if delivery.title:
            values["title"] = delivery.title
        if delivery.task.due_date is not None:
            values["due_date"] = delivery.task.due_date
        if delivery.task.importance is not None:
            values["importance"] = delivery.task.importance
        if delivery.task.urgency is not None:
            values["urgency"] = delivery.task.urgency
        new_version = await tasks.update_task(
            session,
            org_id=org_id,
            actor_id=actor_id,
            task_id=task.id,
            expected_version=int(task.version),
            values=values,
            channel="api",
        )
        return await _record(
            session,
            item=item,
            delivery=delivery,
            target_id=task.id,
            target_version=int(new_version),
            outcome=IngestOutcome.updated,
            project_tag_id=project,
        )
    return await _record(
        session,
        item=item,
        delivery=delivery,
        target_id=task.id,
        target_version=item.target_version,
        outcome=IngestOutcome.kept_local_edits,
        project_tag_id=project,
    )


__all__ = [
    "MAX_CONNECTOR_TAGS",
    "MAX_ROUTE_PROJECTS",
    "RAW_PREFIX",
    "UNCHANGED",
    "AuthenticatedConnector",
    "ConnectorTags",
    "Delivery",
    "DeliveryResult",
    "MintResult",
    "TaskFields",
    "authenticate",
    "create",
    "delete_revoked",
    "deliver",
    "is_ingest_key",
    "list_connectors",
    "load_connector",
    "revoke",
    "rotate",
    "route_projects_of",
    "tags_of",
    "update",
]
