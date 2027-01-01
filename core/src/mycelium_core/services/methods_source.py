"""Explicit methods source binding, per-part drift, process-pool build, and unit diff.

Complements :mod:`mycelium_core.services.methods` for the Zero-Git Handbooks
architecture (ADR-0138, 2027-01-01 amendment):

- Source project binding (``method_sources``) and explicit per-note delivery
  roles (``method_source_notes``: ``rules | stack | config``). Notes with no
  row are never compiled or delivered.
- Drift detection compares current ``NotePart`` digests, order, and membership
  against the active release manifest's locked note entries — never
  ``note.version``, so metadata edits (e.g. renames) never cause false drift.
- Compilation and secret scanning run in a bounded ``ProcessPoolExecutor``
  (pure-Python ``re`` in ``redact.py`` holds the GIL) with NO database
  transaction held open; a second transaction locks the notes and re-checks
  every part ``(id, version, sha256)`` before persisting.
- Compiled-unit diff compares ``bundle.json`` units directly between candidate
  and active releases so humans review the exact text agents will receive.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent_harness_adapters.compiler import (
    MAX_SOURCE_BYTES,
    CompileError,
    SourceNote,
    SourcePart,
    compile_source,
)
from mycelium_core import archive
from mycelium_core.archive import ArchiveKind, Content
from mycelium_core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PayloadTooLargeError,
    QuotaExceededError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Role
from mycelium_core.models.methods import (
    Emptied,
    MethodBlob,
    MethodNoteRole,
    MethodRelease,
    MethodReleaseFile,
    MethodSource,
    MethodSourceNote,
)
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.services import audit, methods_budget, note_lineage, personal_workspace
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import methods as methods_svc
from mycelium_core.services.rbac import require_role

BUILD_TIMEOUT_S: Final[float] = 15.0
_MAX_POOL_WORKERS: Final[int] = 2

_CONFIG_MANIFEST_PATHS: Final[frozenset[str]] = frozenset(
    {"why/registers.md", "facets.md", "install/paths.txt", "install/texts.md"}
)
_EXCLUDED_RULE_PATHS: Final[frozenset[str]] = frozenset(
    {"why/00-conventions.md", "why/bands.md", "why/coverage.md"}
)

_POOL: ProcessPoolExecutor | None = None
_IN_FLIGHT: set[uuid.UUID] = set()


def _get_pool() -> ProcessPoolExecutor:
    global _POOL
    if _POOL is None:
        _POOL = ProcessPoolExecutor(max_workers=_MAX_POOL_WORKERS)
    return _POOL


def shutdown_pool() -> None:
    """Cleanly stop the compile process pool (used on app shutdown)."""
    global _POOL
    if _POOL is not None:
        _POOL.shutdown(wait=False, cancel_futures=True)
        _POOL = None


def _require_person_sync(is_person: bool) -> None:
    if not is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)


def _classify_manifest_path(path: str) -> MethodNoteRole | None:
    """Seed role classification strictly from a stored release's manifest path."""
    if path in _CONFIG_MANIFEST_PATHS:
        return MethodNoteRole.config
    if path.startswith("stacks/"):
        return MethodNoteRole.stack
    if path.startswith("why/") and path not in _EXCLUDED_RULE_PATHS:
        return MethodNoteRole.rules
    return None


@dataclass(frozen=True, slots=True)
class SnapshotPart:
    id: str
    version: int
    body: str
    sha256: str
    ord: int


@dataclass(frozen=True, slots=True)
class SnapshotNote:
    note_id: uuid.UUID
    title: str
    role: Literal["rules", "stack", "config"]
    parts: tuple[SnapshotPart, ...]
    path_hint: str | None = None

    def as_wire(self) -> dict[str, Any]:
        return {
            "note_id": str(self.note_id),
            "title": self.title,
            "role": self.role,
            "path_hint": self.path_hint,
            "parts": [
                {
                    "id": p.id,
                    "version": p.version,
                    "body": p.body,
                    "sha256": p.sha256,
                }
                for p in self.parts
            ],
        }


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    source_id: uuid.UUID
    org_id: uuid.UUID
    person_id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    notes: tuple[SnapshotNote, ...]


@dataclass(frozen=True, slots=True)
class CompiledPayload:
    bundle_bytes: bytes
    routing_bytes: bytes
    source_files: dict[str, bytes]
    unit_count: int
    rule_ids: tuple[str, ...]
    kit_refs: dict[str, list[str]] = field(default_factory=dict)
    file_by_note_id: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SourceNoteEntry:
    note_id: uuid.UUID
    title: str
    role: MethodNoteRole | None
    part_count: int
    changed: bool


@dataclass(frozen=True, slots=True)
class SourceView:
    source: MethodSource | None
    project_name: str | None
    notes: tuple[SourceNoteEntry, ...]
    notes_changed: int
    personal_workspace: bool = False


@dataclass(frozen=True, slots=True)
class UnitChange:
    id: str
    group: str
    name: str
    change: methods_svc.Change
    before_text: str | None
    after_text: str | None


# --- Process-pool worker (top-level, picklable, no DB access) -----------------


def compile_and_scan_worker(raw_notes: list[dict[str, Any]]) -> dict[str, Any]:
    """Compile source notes and run secret scanning outside the event-loop GIL."""
    try:
        parsed_notes = [
            SourceNote(
                note_id=n["note_id"],
                title=n["title"],
                role=n["role"],
                path_hint=n.get("path_hint"),
                parts=tuple(
                    SourcePart(
                        id=p["id"],
                        version=p["version"],
                        body=p["body"],
                        sha256=p["sha256"],
                    )
                    for p in n["parts"]
                ),
            )
            for n in raw_notes
        ]
        compiled = compile_source(parsed_notes)
    except CompileError as exc:
        return {"error_kind": "compile", "reason": str(exc)}

    for path, data in compiled.source_files.items():
        found = methods_svc.secrets_in(data)
        if found:
            return {
                "error_kind": "secret",
                "path": path,
                "line": found[0].line,
                "sha256": hashlib.sha256(data).hexdigest(),
                "count": len(found),
            }

    bundle_bytes = (
        json.dumps(compiled.bundle, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    ).encode("utf-8")
    routing_bytes = (
        json.dumps(compiled.routing, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    ).encode("utf-8")
    return {
        "error_kind": None,
        "bundle_bytes": bundle_bytes,
        "routing_bytes": routing_bytes,
        "source_files": compiled.source_files,
        "unit_count": compiled.unit_count,
        "rule_ids": list(compiled.rule_ids),
        "kit_refs": compiled.kit_refs,
        "file_by_note_id": compiled.file_by_note_id,
    }


def _unpack_worker_result(result: dict[str, Any]) -> CompiledPayload:
    kind = result.get("error_kind")
    if kind == "compile":
        raise UnprocessableError(
            MessageCode.METHODS_COMPILE_ERROR,
            reason=str(result.get("reason") or "invalid source"),
        )
    if kind == "secret":
        raise UnprocessableError(
            MessageCode.METHODS_SECRET_FOUND,
            path=str(result["path"]),
            line=int(result["line"]),
            sha256=str(result["sha256"]),
            count=int(result["count"]),
        )
    return CompiledPayload(
        bundle_bytes=result["bundle_bytes"],
        routing_bytes=result["routing_bytes"],
        source_files=result["source_files"],
        unit_count=int(result["unit_count"]),
        rule_ids=tuple(result["rule_ids"]),
        kit_refs=dict(result.get("kit_refs") or {}),
        file_by_note_id=dict(result.get("file_by_note_id") or {}),
    )


async def run_compile_isolated(snapshot: SourceSnapshot) -> CompiledPayload:
    """Compile and scan ``snapshot`` in a worker process with hard timeout."""
    loop = asyncio.get_running_loop()
    raw = [n.as_wire() for n in snapshot.notes]
    try:
        result = await asyncio.wait_for(
            loop.run_in_executor(_get_pool(), compile_and_scan_worker, raw),
            timeout=BUILD_TIMEOUT_S,
        )
    except TimeoutError as exc:
        raise UnprocessableError(
            MessageCode.METHODS_COMPILE_ERROR,
            reason=f"compilation exceeded {int(BUILD_TIMEOUT_S)}s timeout",
        ) from exc
    return _unpack_worker_result(result)


# --- Source binding & note roles ----------------------------------------------


async def _manifest_note_parts(
    session: AsyncSession, release: MethodRelease | None
) -> tuple[dict[uuid.UUID, list[tuple[uuid.UUID, str]]], dict[uuid.UUID, str]]:
    """Return ``(note_id -> [(part_id, sha256)], note_id -> manifest_path)``."""
    if release is None or release.emptied_at is not None:
        return {}, {}
    raw = (
        await session.execute(select(MethodRelease.manifest).where(MethodRelease.id == release.id))
    ).scalar_one_or_none()
    if raw is None:
        return {}, {}
    parsed = json.loads(raw)
    by_note: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
    path_by_note: dict[uuid.UUID, str] = {}
    for entry in parsed.get("files") or []:
        note_meta = entry.get("note")
        if not isinstance(note_meta, Mapping) or not note_meta.get("id"):
            continue
        nid = uuid.UUID(str(note_meta["id"]))
        parts = [
            (uuid.UUID(str(p["id"])), str(p["sha256"])) for p in (note_meta.get("parts") or [])
        ]
        by_note[nid] = parts
        if isinstance(entry.get("path"), str):
            path_by_note[nid] = entry["path"]
    return by_note, path_by_note


async def _project_notes_with_parts(
    session: AsyncSession, *, org_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[list[Note], dict[uuid.UUID, list[NotePart]]]:
    notes = list(
        (
            await session.execute(
                select(Note)
                .join(NoteTag, NoteTag.note_id == Note.id)
                .where(
                    Note.org_id == org_id,
                    Note.deleted_at.is_(None),
                    Note.is_archived.is_(False),
                    NoteTag.tag_id == project_id,
                )
                .order_by(Note.title.asc(), Note.id.asc())
            )
        ).scalars()
    )
    if not notes:
        return [], {}
    part_rows = list(
        (
            await session.execute(
                select(NotePart)
                .where(NotePart.note_id.in_([n.id for n in notes]))
                .order_by(NotePart.note_id, NotePart.ord.asc(), NotePart.id.asc())
            )
        ).scalars()
    )
    parts_by_note: dict[uuid.UUID, list[NotePart]] = {}
    for p in part_rows:
        parts_by_note.setdefault(p.note_id, []).append(p)
    return notes, parts_by_note


def _part_digest_list(parts: Sequence[NotePart]) -> list[tuple[uuid.UUID, str]]:
    return [(p.id, hashlib.sha256(p.body.encode("utf-8")).hexdigest()) for p in parts]


async def get_source_view(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> SourceView:
    is_personal = await personal_workspace.personal_owner(session, org_id) is not None
    source = (
        await session.execute(
            select(MethodSource).where(
                MethodSource.org_id == org_id,
                MethodSource.person_id == actor_id,
            )
        )
    ).scalar_one_or_none()
    if source is None:
        return SourceView(
            source=None,
            project_name=None,
            notes=(),
            notes_changed=0,
            personal_workspace=is_personal,
        )

    project = await session.get(Tag, source.project_id)
    project_name = project.name if project is not None else None
    notes, parts_by_note = await _project_notes_with_parts(
        session, org_id=org_id, project_id=source.project_id
    )
    role_rows = (
        await session.execute(
            select(MethodSourceNote.note_id, MethodSourceNote.role).where(
                MethodSourceNote.source_id == source.id
            )
        )
    ).all()
    roles: dict[uuid.UUID, MethodNoteRole] = {nid: MethodNoteRole(r) for nid, r in role_rows}

    active = (await methods_svc.bundle_for(session)).release
    active_parts, _active_paths = await _manifest_note_parts(session, active)

    entries: list[SourceNoteEntry] = []
    changed_count = 0
    for note in notes:
        role = roles.get(note.id)
        parts = parts_by_note.get(note.id, [])
        changed = False
        if role is not None:
            if active is None or note.id not in active_parts:
                changed = True
            else:
                changed = _part_digest_list(parts) != active_parts[note.id]
        elif note.id in active_parts:
            # Previously included in active release, now excluded.
            changed = True
        if changed:
            changed_count += 1
        entries.append(
            SourceNoteEntry(
                note_id=note.id,
                title=note.title or note.id.hex[:8],
                role=role,
                part_count=len(parts),
                changed=changed,
            )
        )

    # Notes that were in the active release but deleted/removed from the project.
    present_ids = {n.id for n in notes}
    for removed_id in active_parts.keys() - present_ids:
        if removed_id in roles or active is not None:
            changed_count += 1

    return SourceView(
        source=source,
        project_name=project_name,
        notes=tuple(entries),
        notes_changed=changed_count,
        personal_workspace=is_personal,
    )


async def set_source(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
) -> SourceView:
    """Bind the person's methods source project (human-only; refuses personal workspaces)."""
    _require_person_sync((await caller_svc.current(session)).is_person)
    await require_role(session, org_id, actor_id, Role.member)
    await methods_svc.refuse_personal(session, org_id)

    project = await session.get(Tag, project_id)
    if project is None or project.org_id != org_id or project.kind is not TagKind.project:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)

    existing = (
        await session.execute(
            select(MethodSource).where(
                MethodSource.org_id == org_id,
                MethodSource.person_id == actor_id,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        source = MethodSource(
            id=uuid.uuid4(),
            org_id=org_id,
            person_id=actor_id,
            project_id=project_id,
        )
        session.add(source)
        await session.flush()
    else:
        changed_project = existing.project_id != project_id
        existing.project_id = project_id
        if changed_project:
            await session.execute(
                delete(MethodSourceNote).where(MethodSourceNote.source_id == existing.id)
            )
        await session.flush()
        source = existing

    # Auto-seed explicit roles if this project has notes in the active release manifest.
    existing_roles = (
        await session.execute(
            select(func.count())
            .select_from(MethodSourceNote)
            .where(MethodSourceNote.source_id == source.id)
        )
    ).scalar_one()
    if existing_roles == 0:
        active = (await methods_svc.bundle_for(session)).release
        if active is not None and active.project_id == project_id:
            _parts, path_by_note = await _manifest_note_parts(session, active)
            present = set(
                (
                    await session.execute(
                        select(Note.id)
                        .join(NoteTag, NoteTag.note_id == Note.id)
                        .where(
                            Note.org_id == org_id,
                            Note.deleted_at.is_(None),
                            NoteTag.tag_id == project_id,
                            Note.id.in_(list(path_by_note)) if path_by_note else text("false"),
                        )
                    )
                ).scalars()
            )
            seed_rows = []
            for nid, path in path_by_note.items():
                if nid not in present:
                    continue
                role = _classify_manifest_path(path)
                if role is not None:
                    seed_rows.append(
                        {
                            "source_id": source.id,
                            "note_id": nid,
                            "org_id": org_id,
                            "person_id": actor_id,
                            "role": role.value,
                        }
                    )
            if seed_rows:
                await session.execute(insert(MethodSourceNote), seed_rows)

    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="method_source",
        entity_id=source.id,
        action="configured",
        diff={"project_id": str(project_id), "project_name": project.name},
    )
    return await get_source_view(session, org_id=org_id, actor_id=actor_id)


async def set_source_note_role(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note_id: uuid.UUID,
    role: MethodNoteRole | None,
) -> SourceView:
    """Set or remove a note's explicit delivery role (human-only)."""
    _require_person_sync((await caller_svc.current(session)).is_person)
    await require_role(session, org_id, actor_id, Role.member)
    await methods_svc.refuse_personal(session, org_id)

    source = (
        await session.execute(
            select(MethodSource).where(
                MethodSource.org_id == org_id,
                MethodSource.person_id == actor_id,
            )
        )
    ).scalar_one_or_none()
    if source is None:
        raise UnprocessableError(MessageCode.METHODS_SOURCE_NOT_SET)

    if role is None:
        await session.execute(
            delete(MethodSourceNote).where(
                MethodSourceNote.source_id == source.id,
                MethodSourceNote.note_id == note_id,
            )
        )
    else:
        in_project = (
            await session.execute(
                select(Note.id)
                .join(NoteTag, NoteTag.note_id == Note.id)
                .where(
                    Note.id == note_id,
                    Note.org_id == org_id,
                    Note.deleted_at.is_(None),
                    NoteTag.tag_id == source.project_id,
                )
            )
        ).scalar_one_or_none()
        if in_project is None:
            raise UnprocessableError(MessageCode.METHODS_NOTE_NOT_IN_SOURCE)
        await session.execute(
            pg_insert(MethodSourceNote)
            .values(
                source_id=source.id,
                note_id=note_id,
                org_id=org_id,
                person_id=actor_id,
                role=role.value,
            )
            .on_conflict_do_update(
                index_elements=["source_id", "note_id"],
                set_={"role": role.value},
            )
        )

    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="method_source",
        entity_id=source.id,
        action="note_role_set",
        diff={"note_id": str(note_id), "role": role.value if role else None},
    )
    return await get_source_view(session, org_id=org_id, actor_id=actor_id)


# --- Snapshot, persist & compiled-unit diff -----------------------------------


def enter_build(person_id: uuid.UUID) -> None:
    if person_id in _IN_FLIGHT:
        raise QuotaExceededError(MessageCode.METHODS_BUILD_IN_PROGRESS)
    _IN_FLIGHT.add(person_id)


def leave_build(person_id: uuid.UUID) -> None:
    _IN_FLIGHT.discard(person_id)


async def snapshot_source(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> SourceSnapshot:
    """TX 1: snapshot explicitly marked notes and parts without locking."""
    _require_person_sync((await caller_svc.current(session)).is_person)
    await require_role(session, org_id, actor_id, Role.member)
    await methods_svc.refuse_personal(session, org_id)

    source = (
        await session.execute(
            select(MethodSource).where(
                MethodSource.org_id == org_id,
                MethodSource.person_id == actor_id,
            )
        )
    ).scalar_one_or_none()
    if source is None:
        raise UnprocessableError(MessageCode.METHODS_SOURCE_NOT_SET)

    project = await session.get(Tag, source.project_id)
    if project is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)

    role_rows = (
        await session.execute(
            select(MethodSourceNote.note_id, MethodSourceNote.role).where(
                MethodSourceNote.source_id == source.id
            )
        )
    ).all()
    if not role_rows:
        raise UnprocessableError(
            MessageCode.METHODS_COMPILE_ERROR,
            reason="no notes are marked for delivery in this source project",
        )
    roles: dict[uuid.UUID, Literal["rules", "stack", "config"]] = {}
    for nid, r in role_rows:
        if r in ("rules", "stack", "config"):
            roles[nid] = r
    notes = list(
        (
            await session.execute(
                select(Note)
                .join(NoteTag, NoteTag.note_id == Note.id)
                .where(
                    Note.org_id == org_id,
                    Note.deleted_at.is_(None),
                    Note.is_archived.is_(False),
                    NoteTag.tag_id == source.project_id,
                    Note.id.in_(list(roles)),
                )
                .order_by(Note.id.asc())
            )
        ).scalars()
    )
    if len(notes) != len(roles):
        raise ConflictError(MessageCode.METHODS_SOURCE_CHANGED)

    part_rows = list(
        (
            await session.execute(
                select(NotePart)
                .where(NotePart.note_id.in_([n.id for n in notes]))
                .order_by(NotePart.note_id, NotePart.ord.asc(), NotePart.id.asc())
            )
        ).scalars()
    )
    parts_by_note: dict[uuid.UUID, list[NotePart]] = {}
    for p in part_rows:
        parts_by_note.setdefault(p.note_id, []).append(p)

    # Carry manifest path_hint when present so config notes retain role hints.
    active = (await methods_svc.bundle_for(session)).release
    _active_parts, path_by_note = await _manifest_note_parts(session, active)

    total_bytes = 0
    snap_notes: list[SnapshotNote] = []
    for note in notes:
        parts = parts_by_note.get(note.id, [])
        snap_parts: list[SnapshotPart] = []
        for p in parts:
            raw = p.body.encode("utf-8")
            total_bytes += len(raw)
            if total_bytes > MAX_SOURCE_BYTES:
                raise PayloadTooLargeError(MessageCode.ARCHIVE_TOO_BIG, limit=MAX_SOURCE_BYTES)
            snap_parts.append(
                SnapshotPart(
                    id=str(p.id),
                    version=p.version,
                    body=p.body,
                    sha256=hashlib.sha256(raw).hexdigest(),
                    ord=p.ord,
                )
            )
        snap_notes.append(
            SnapshotNote(
                note_id=note.id,
                title=note.title or note.id.hex[:8],
                role=roles[note.id],
                parts=tuple(snap_parts),
                path_hint=path_by_note.get(note.id),
            )
        )
    return SourceSnapshot(
        source_id=source.id,
        org_id=org_id,
        person_id=actor_id,
        project_id=source.project_id,
        project_name=project.name,
        notes=tuple(snap_notes),
    )


async def persist_compiled_release(
    session: AsyncSession,
    snapshot: SourceSnapshot,
    payload: CompiledPayload,
) -> MethodRelease:
    """TX 2: lock notes, verify snapshot versions unchanged, validate budget, store."""
    wanted = {n.note_id for n in snapshot.notes}
    await note_lineage.hold_lineage(session, wanted, require=False)
    await methods_svc._serial(session, snapshot.org_id)

    # Re-verify every source note's role and exact part (id, version, sha256).
    role_rows: dict[uuid.UUID, str] = {
        nid: r
        for nid, r in (
            await session.execute(
                select(MethodSourceNote.note_id, MethodSourceNote.role).where(
                    MethodSourceNote.source_id == snapshot.source_id
                )
            )
        ).all()
    }
    if set(role_rows) != wanted:
        raise ConflictError(MessageCode.METHODS_SOURCE_CHANGED)
    for sn in snapshot.notes:
        if role_rows.get(sn.note_id) != sn.role:
            raise ConflictError(MessageCode.METHODS_SOURCE_CHANGED)
        current_parts = list(
            (
                await session.execute(
                    select(NotePart)
                    .where(NotePart.note_id == sn.note_id)
                    .order_by(NotePart.ord.asc(), NotePart.id.asc())
                )
            ).scalars()
        )
        cur_sig = [
            (str(p.id), p.version, hashlib.sha256(p.body.encode("utf-8")).hexdigest())
            for p in current_parts
        ]
        snap_sig = [(p.id, p.version, p.sha256) for p in sn.parts]
        if cur_sig != snap_sig:
            raise ConflictError(MessageCode.METHODS_SOURCE_CHANGED)

    # Validate context budget and duplicate rules before persisting.
    await methods_budget.validate_release_bytes(
        session, person_id=snapshot.person_id, bundle_bytes=payload.bundle_bytes
    )

    # Map source_files back to SnapshotNote deterministically via file_by_note_id.
    snap_by_id = {str(sn.note_id): sn for sn in snapshot.notes}
    note_by_file: dict[str, SnapshotNote] = {
        fname: snap_by_id[nid]
        for nid, fname in payload.file_by_note_id.items()
        if nid in snap_by_id
    }

    files: dict[str, Content] = {
        "bundle.json": Content(payload.bundle_bytes),
        "routing.json": Content(payload.routing_bytes),
        **{path: Content(data) for path, data in payload.source_files.items()},
    }
    size = sum(len(c.data) for c in files.values())

    existing_count = (
        await session.execute(
            select(func.count())
            .select_from(MethodRelease)
            .where(
                MethodRelease.org_id == snapshot.org_id,
                MethodRelease.person_id == snapshot.person_id,
            )
        )
    ).scalar_one()
    declared_version = f"r{int(existing_count) + 1}"

    entries: dict[str, dict[str, Any]] = {}
    for path, content in files.items():
        ent = archive.entry(content)
        if path in note_by_file:
            sn = note_by_file[path]
            ent["note"] = {
                "id": str(sn.note_id),
                "parts": [{"id": p.id, "version": p.version, "sha256": p.sha256} for p in sn.parts],
            }
        entries[path] = ent

    manifest = archive.manifest_of(
        ArchiveKind.methods,
        entries,
        project={"id": str(snapshot.project_id), "name": snapshot.project_name},
        version=declared_version,
        commit="",
    )
    digest = hashlib.sha256(manifest).hexdigest()

    # Identical compiled content + manifest returns existing release idempotently.
    # Compare ignoring version label by checking (bundle_sha, routing_sha, source set).
    same = (
        await session.execute(
            select(MethodRelease).where(
                MethodRelease.org_id == snapshot.org_id,
                MethodRelease.person_id == snapshot.person_id,
                MethodRelease.manifest_sha256 == digest,
                MethodRelease.emptied_why.is_distinct_from(Emptied.expired),
            )
        )
    ).scalar_one_or_none()
    if same is not None:
        methods_svc._refuse_emptied(same)
        return same

    # Check if the latest non-emptied release has identical file hashes (no-op build).
    latest = (
        await session.execute(
            select(MethodRelease)
            .where(
                MethodRelease.org_id == snapshot.org_id,
                MethodRelease.person_id == snapshot.person_id,
                MethodRelease.emptied_at.is_(None),
            )
            .order_by(MethodRelease.created_at.desc(), MethodRelease.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is not None:
        latest_map = {f.path: f.sha256 for f in await methods_svc.files_of(session, latest.id)}
        cur_map = {path: content.sha256 for path, content in files.items()}
        if latest_map == cur_map:
            return latest

    mine = (
        MethodBlob.org_id == snapshot.org_id,
        MethodBlob.person_id == snapshot.person_id,
    )
    digests = {c.sha256: c for c in files.values()}
    stored = set(
        (
            await session.execute(
                select(MethodBlob.sha256).where(*mine, MethodBlob.sha256.in_(digests))
            )
        ).scalars()
    )
    new_blobs = [digests[sha] for sha in digests.keys() - stored]
    await methods_svc._refuse_over_the_day(session, mine, sum(len(c.data) for c in new_blobs))

    release = MethodRelease(
        id=uuid.uuid4(),
        org_id=snapshot.org_id,
        person_id=snapshot.person_id,
        project_id=snapshot.project_id,
        declared_version=declared_version,
        declared_commit="",
        manifest=manifest,
        manifest_sha256=digest,
        file_count=len(files),
        byte_count=size,
    )
    session.add(release)
    await session.flush()

    whose = {"org_id": snapshot.org_id, "person_id": snapshot.person_id}
    for content in new_blobs:
        await session.execute(
            pg_insert(MethodBlob)
            .values(**whose, sha256=content.sha256, data=content.data)
            .on_conflict_do_nothing()
        )
    await session.execute(
        insert(MethodReleaseFile),
        [
            {
                **whose,
                "release_id": release.id,
                "path": path,
                "sha256": content.sha256,
                "size": len(content.data),
                "executable": False,
                "secret_example": False,
                "note_id": note_by_file[path].note_id if path in note_by_file else None,
            }
            for path, content in files.items()
        ],
    )
    await audit.log(
        session,
        org_id=snapshot.org_id,
        actor_id=snapshot.person_id,
        entity=methods_svc.ENTITY,
        entity_id=release.id,
        action="built",
        diff={
            "manifest_sha256": digest,
            "files": len(files),
            "bytes": size,
            "units": payload.unit_count,
            "source_build": True,
        },
    )
    return release


def _units_from_bundle_bytes(raw: bytes | None) -> dict[str, tuple[str, str, str]]:
    """Return ``unit_id -> (group_name, unit_name, text)`` for a schema-4 bundle."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, Mapping) or data.get("schema") != 4:
        return {}
    out: dict[str, tuple[str, str, str]] = {}
    for group in data.get("groups") or []:
        gname = str(group.get("name") or "")
        for unit in group.get("units") or []:
            uid = str(unit.get("id") or "")
            out[uid] = (gname, str(unit.get("name") or uid), str(unit.get("text") or ""))
    return out


async def unit_diff(
    session: AsyncSession,
    release: MethodRelease,
    against: MethodRelease | None,
) -> list[UnitChange]:
    """Return compiled unit-level text diffs between ``release`` and ``against``."""
    cand_bytes = await methods_svc.bundle_bytes_for_release(session, release)
    base_bytes = (
        await methods_svc.bundle_bytes_for_release(session, against)
        if against is not None
        else None
    )
    cand = _units_from_bundle_bytes(cand_bytes)
    base = _units_from_bundle_bytes(base_bytes)
    changes: list[UnitChange] = []
    for uid in sorted(cand.keys() | base.keys()):
        new, old = cand.get(uid), base.get(uid)
        if new is not None and old is not None:
            if new[2] == old[2]:
                continue
            changes.append(
                UnitChange(
                    id=uid,
                    group=new[0],
                    name=new[1],
                    change=methods_svc.Change.changed,
                    before_text=old[2],
                    after_text=new[2],
                )
            )
        elif new is not None:
            changes.append(
                UnitChange(
                    id=uid,
                    group=new[0],
                    name=new[1],
                    change=methods_svc.Change.added,
                    before_text=None,
                    after_text=new[2],
                )
            )
        elif old is not None:
            changes.append(
                UnitChange(
                    id=uid,
                    group=old[0],
                    name=old[1],
                    change=methods_svc.Change.removed,
                    before_text=old[2],
                    after_text=None,
                )
            )
    return changes
