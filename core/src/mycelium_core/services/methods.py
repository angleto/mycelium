"""The releases of a person's methods: how one is built, who receives it, and
what takes it away (task b2b4f38b).

A person's methods are notes of one project and the files of a repository. A
release is what they were at one moment: every file with its bytes, under a
manifest that lists their digests. A person approves the digest of the
manifest, and from then on their sessions and their machines receive that.

**Which bundle answers whom** (:func:`bundle_for`), in words: *the bundle
answers a person, never a workspace. A session receives the active release of
the person it acts for, if there is one, in whatever workspace it is. Who else
is in the workspace does not matter, its owner included.* The person is found
by the database (``method_person``, migration 0141): from the user the session
was opened for or, for a machine, from the digest of its credential, on every
read, so a revoked or expired one reads nothing whatever this module forgets.

**The bytes are the release's own.** A release does not name versions of notes
to be read again later: past the retention of the revisions, and after an
erasure, a version is not there any more. Composing a file reads the version
its lock names wherever it still is, the part, the bin or the revisions, and
stops naming the part when it is nowhere. The current version never takes its
place.

**What is refused in one**: a part or a file whose bytes are not the digest
the lock gives; a note of another project, since a lock holds free ids; bytes
with a recognisable secret, unless they were declared an invented example,
byte for byte under that path. What the recogniser misses is in
``mycelium_core.redact``.

Not checked, because the server cannot: that the version and the commit a
release declares are the ones it was made from. The bundle and its cases are
files like any other here: nothing reads what a rule says.
"""

from __future__ import annotations

import asyncio
import datetime
import enum
import hashlib
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import insert, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import archive
from mycelium_core.archive import ArchiveKind, Content, Limits
from mycelium_core.config import get_settings
from mycelium_core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Role
from mycelium_core.models.methods import (
    ActivationEnd,
    Emptied,
    MethodActivation,
    MethodBlob,
    MethodRelease,
    MethodReleaseFile,
)
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.redact import Finding, findings
from mycelium_core.services import audit, methods_budget, note_lineage, personal_workspace
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.agent_setup import refuse_reserved_bootstrap_paths
from mycelium_core.services.rbac import require_role

ENTITY = "method_release"

#: Measured on the release of 25 December 2026: 546 files, 3.9 MB, 1.25
#: compressed.
LIMITS: Final = Limits(files=2_000, bytes=16 * 1024 * 1024)
#: What a request may carry, below what the proxy takes (12 MB).
UPLOAD_MAX: Final = 10 * 1024 * 1024
#: A lock holds ids and digests, some 150 bytes a part.
LOCK_MAX: Final = 2 * 1024 * 1024
#: The file of the release's own script.
RELEASE_FILE: Final = "release.json"

#: A text is read by the recogniser in pieces of this many characters, cut at
#: a line, each beginning this far back in the one before. Its rules hold the
#: interpreter while they run: 0.11 s on a text of 291 000 characters, the
#: largest of a real release, and it would be 1.6 on one of 4 MB.
_SCANNED, _SCANNED_AGAIN = 65_536, 8_192

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


# --- what the two files that describe a release say ---------------------------


class _Data(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=False)


class LockedPart(_Data):
    id: uuid.UUID
    version: int
    sha256: Digest


class LockedFile(_Data):
    note: uuid.UUID
    sha256: Digest
    parts: Annotated[list[LockedPart], Field(min_length=1)]


class Lock(_Data):
    """Which part of which note, at which version, makes each file. Its order
    of the parts is the file's, whatever the note's is by now."""

    format: Literal[2, 3]
    project: str
    files: dict[str, LockedFile]


class Described(_Data):
    """A file the release's script describes; ``schema`` is the number of its
    own format, which the server carries and does not interpret."""

    model_config = ConfigDict(extra="forbid")

    path: str
    schema_number: int = Field(alias="schema")
    sha256: Digest


class SecretExample(_Data):
    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: Digest


class Declared(_Data):
    """``release.json``. A field this does not know is refused rather than
    dropped: whoever wrote it believes it is read."""

    model_config = ConfigDict(extra="forbid")

    format: Literal[1]
    version: Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")]
    commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    bundle: Described
    cases: Described
    lock: Described
    secret_examples: Annotated[list[SecretExample], Field(max_length=100)]


def _read[M: BaseModel](model: type[M], raw: bytes, name: str) -> M:
    try:
        return model.model_validate_json(raw)
    except ValidationError as exc:
        first = exc.errors(include_url=False)[0]
        where = ".".join(str(x) for x in first["loc"]) or "."
        raise UnprocessableError(
            MessageCode.METHODS_FILE_INVALID, path=name, field=where, reason=first["msg"]
        ) from exc


def read_lock(raw: bytes, name: str = "lock") -> Lock:
    lock = _read(Lock, raw, name)
    archive.refuse_paths(lock.files)
    refuse_reserved_bootstrap_paths(lock.files)
    return lock


# --- composing the files a lock names ------------------------------------------


@dataclass(frozen=True, slots=True)
class Composed:
    content: Content
    source: LockedFile


async def _hold_notes(
    session: AsyncSession, *, org_id: uuid.UUID, project_id: uuid.UUID, lock: Lock
) -> None:
    """The notes of the lock, held until the commit as every writer of
    something made from a note holds them (docs/adr/0106, decision 6): an
    erasure waits and finds the release, or this finds the note gone. Each is
    a note of ``project_id``, not in the bin and not waiting for review."""
    project = await session.get(Tag, project_id)
    if project is None or project.org_id != org_id or project.kind is not TagKind.project:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    if project.name != lock.project:
        raise UnprocessableError(
            MessageCode.METHODS_LOCK_PROJECT, given=lock.project, project=project.name
        )
    wanted = {f.note for f in lock.files.values()}
    await note_lineage.hold_lineage(session, wanted, require=False)
    held = set(
        (
            await session.execute(
                select(Note.id)
                .join(NoteTag, NoteTag.note_id == Note.id)
                .where(
                    Note.id.in_(wanted),
                    Note.org_id == org_id,
                    Note.deleted_at.is_(None),
                    NoteTag.tag_id == project_id,
                )
            )
        ).scalars()
    )
    for path, locked in lock.files.items():
        if locked.note not in held:
            raise UnprocessableError(
                MessageCode.METHODS_NOTE_NOT_THERE, path=path, note=str(locked.note)
            )


type _Key = tuple[uuid.UUID, uuid.UUID, int]


async def _bodies(session: AsyncSession, *, wanted: set[_Key]) -> dict[_Key, str]:
    """The body of each (note, part, version), from the first place that has
    it: the part as it is, the bin, the note's revisions."""
    found: dict[_Key, str] = {}
    parts = {p for _, p, _ in wanted}
    current = await session.execute(
        select(NotePart.note_id, NotePart.id, NotePart.version, NotePart.body).where(
            NotePart.id.in_(parts)
        )
    )
    binned = await session.execute(
        select(
            NotePartTrash.note_id, NotePartTrash.id, NotePartTrash.part_version, NotePartTrash.body
        ).where(NotePartTrash.id.in_(parts))
    )
    for note, part, version, body in (*current.all(), *binned.all()):
        if (note, part, version) in wanted:
            found.setdefault((note, part, version), body)
    left = wanted - found.keys()
    if left:
        # A revision photographs every part its note held.
        photographed = await session.execute(
            text(
                "SELECT DISTINCT r.entity_id, (p ->> 'id')::uuid, (p ->> 'version')::bigint,"
                "       p ->> 'body'"
                "  FROM entity_revision r"
                "  CROSS JOIN LATERAL jsonb_array_elements("
                "       CASE WHEN jsonb_typeof(r.snapshot -> 'parts') = 'array'"
                "            THEN r.snapshot -> 'parts' ELSE '[]'::jsonb END) p"
                " WHERE r.entity_kind = 'note' AND r.entity_id = ANY(:notes)"
                "   AND p ->> 'id' = ANY(:parts) AND p ->> 'body' IS NOT NULL"
            ),
            {
                "notes": list({n for n, _, _ in left}),
                "parts": [str(p) for p in {p for _, p, _ in left}],
            },
        )
        for note, part, version, body in photographed.all():
            if (note, part, version) in left:
                found.setdefault((note, part, version), body)
    return found


async def compose(
    session: AsyncSession, *, org_id: uuid.UUID, project_id: uuid.UUID, lock: Lock
) -> dict[str, Composed]:
    """The files ``lock`` names: the parts in its order with nothing between
    them. A part's title is not in the bytes, so a heading longer than a title
    may be is whole in the part's own text."""
    await _hold_notes(session, org_id=org_id, project_id=project_id, lock=lock)
    bodies = await _bodies(
        session,
        wanted={(f.note, p.id, p.version) for f in lock.files.values() for p in f.parts},
    )
    out: dict[str, Composed] = {}
    for path, locked in lock.files.items():
        pieces: list[bytes] = []
        for part in locked.parts:
            named = {
                "path": path,
                "note": str(locked.note),
                "part": str(part.id),
                "version": part.version,
            }
            body = bodies.get((locked.note, part.id, part.version))
            if body is None:
                raise UnprocessableError(MessageCode.METHODS_PART_GONE, **named)
            piece = body.encode()
            if hashlib.sha256(piece).hexdigest() != part.sha256:
                raise UnprocessableError(MessageCode.METHODS_PART_DIFFERS, **named)
            pieces.append(piece)
        content = Content(b"".join(pieces))
        if content.sha256 != locked.sha256:
            raise UnprocessableError(MessageCode.METHODS_FILE_DIFFERS, path=path)
        out[path] = Composed(content, locked)
    return out


def _entry(content: Content, source: LockedFile | None) -> dict[str, Any]:
    told = archive.entry(content)
    if source is not None:
        told["note"] = {
            "id": str(source.note),
            "parts": [
                {"id": str(p.id), "version": p.version, "sha256": p.sha256} for p in source.parts
            ],
        }
    return told


async def export_notes(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    lock: bytes,
) -> bytes:
    """The archive of the files a lock names, read from their notes."""
    await require_role(session, org_id, actor_id, Role.member)
    named = read_lock(lock)
    composed = await compose(session, org_id=org_id, project_id=project_id, lock=named)
    manifest = archive.manifest_of(
        ArchiveKind.notes,
        {path: _entry(c.content, c.source) for path, c in composed.items()},
        project={"id": str(project_id), "name": named.project},
    )
    return await asyncio.to_thread(
        archive.pack, manifest, {path: c.content for path, c in composed.items()}
    )


# --- secrets -------------------------------------------------------------------


def secrets_in(data: bytes) -> list[Finding]:
    """The recognisable secrets of a file; none in one that is not text.
    Blocking, and slow by the megabyte: run in a thread."""
    try:
        whole = data.decode()
    except UnicodeDecodeError:
        return []
    out: dict[tuple[int, str], Finding] = {}
    start = lines = 0
    while True:
        end = len(whole) if len(whole) - start <= _SCANNED else start + _SCANNED
        if end < len(whole):
            end = whole.rfind("\n", start, end) + 1 or end
        for f in findings(whole[start:end]):
            at = f._replace(line=f.line + lines)
            out.setdefault((at.line, at.masked), at)
        if end == len(whole):
            return sorted(out.values(), key=lambda f: f.line)
        # Back to a line's beginning, so that a line is read whole.
        back = max(whole.rfind("\n", start, end - _SCANNED_AGAIN) + 1, start + 1)
        lines += whole.count("\n", start, back)
        start = back


async def _examples(
    session: AsyncSession,
    *,
    files: Mapping[str, Content],
    stored: Collection[str],
    declared: Declared,
) -> set[str]:
    """The paths ``release.json`` declares to hold an invented example of a
    secret, or a refusal naming the first file where the recogniser stops and
    the release does not.

    Each is a path and a digest: these bytes there. By the path alone a real
    secret, added later to a file already declared, would go unseen; by the
    digest alone, declared where nobody lives, it could stand where a machine
    reads it. Bytes the person's archive already holds are not read again,
    except those that came in as an example of another file."""
    known = {e.path: e.sha256 for e in declared.secret_examples}
    for path, sha in known.items():
        if path not in files:
            raise UnprocessableError(MessageCode.METHODS_FILE_MISSING, path=path)
        if files[path].sha256 != sha:
            raise UnprocessableError(MessageCode.METHODS_FILE_DIFFERS, path=path)
    rows = await session.execute(
        select(MethodReleaseFile.sha256).where(
            MethodReleaseFile.secret_example.is_(True),
            MethodReleaseFile.sha256.in_([c.sha256 for c in files.values()]),
        )
    )
    clean = set(stored) - set(rows.scalars())
    for path, content in files.items():
        if path in known or content.sha256 in clean:
            continue
        if found := await asyncio.to_thread(secrets_in, content.data):
            raise UnprocessableError(
                MessageCode.METHODS_SECRET_FOUND,
                path=path,
                line=found[0].line,
                sha256=content.sha256,
                count=len(found),
            )
    return known.keys() & files.keys()


# --- building ------------------------------------------------------------------


async def _serial(session: AsyncSession, org_id: uuid.UUID) -> None:
    """One writer of this workspace's releases at a time, after the notes it
    holds: the lock the functions of migration 0141 take."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('methods:' || :org, 0))"),
        {"org": str(org_id)},
    )


async def refuse_personal(session: AsyncSession, org_id: uuid.UUID) -> None:
    """No release crosses out of a personal workspace (docs/adr/0101)."""
    if await personal_workspace.personal_owner(session, org_id) is not None:
        raise UnprocessableError(MessageCode.METHODS_PERSONAL_WORKSPACE)


async def build(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    uploaded: Mapping[str, Content],
) -> MethodRelease:
    """A release from the files of a commit and the notes the lock among them
    names. The files that come from notes are composed here, never taken from
    the upload, so no text enters that the notes do not hold. The same content
    is the same release."""
    await require_role(session, org_id, actor_id, Role.member)
    await refuse_personal(session, org_id)
    archive.refuse_paths(uploaded)
    refuse_reserved_bootstrap_paths(uploaded)
    if RELEASE_FILE not in uploaded:
        raise UnprocessableError(MessageCode.METHODS_FILE_MISSING, path=RELEASE_FILE)
    declared = _read(Declared, uploaded[RELEASE_FILE].data, RELEASE_FILE)
    for described in (declared.bundle, declared.cases, declared.lock):
        if described.path not in uploaded:
            raise UnprocessableError(MessageCode.METHODS_FILE_MISSING, path=described.path)
        if uploaded[described.path].sha256 != described.sha256:
            raise UnprocessableError(MessageCode.METHODS_FILE_DIFFERS, path=described.path)
    lock = read_lock(uploaded[declared.lock.path].data, declared.lock.path)
    if both := sorted(lock.files.keys() & uploaded.keys()):
        raise UnprocessableError(MessageCode.METHODS_PATH_IN_BOTH, path=both[0])
    composed = await compose(session, org_id=org_id, project_id=project_id, lock=lock)
    files = {**uploaded, **{path: c.content for path, c in composed.items()}}
    archive.refuse_paths(files)
    refuse_reserved_bootstrap_paths(files)
    size = sum(len(c.data) for c in files.values())
    if len(files) > LIMITS.files:
        raise UnprocessableError(MessageCode.ARCHIVE_TOO_MANY_FILES, limit=LIMITS.files)
    if size > LIMITS.bytes:
        raise UnprocessableError(MessageCode.ARCHIVE_TOO_BIG, limit=LIMITS.bytes)

    await _serial(session, org_id)
    mine = (MethodBlob.org_id == org_id, MethodBlob.person_id == actor_id)
    digests = {c.sha256: c for c in files.values()}
    stored = set(
        (
            await session.execute(
                select(MethodBlob.sha256).where(*mine, MethodBlob.sha256.in_(digests))
            )
        ).scalars()
    )
    examples = await _examples(session, files=files, stored=stored, declared=declared)
    v4_bundle = _v4_bundle_bytes(declared, files)
    if v4_bundle is not None:
        await methods_budget.validate_release_bytes(
            session, person_id=actor_id, bundle_bytes=v4_bundle
        )
    entries = {
        path: _entry(content, composed[path].source if path in composed else None)
        | ({"secret_example": True} if path in examples else {})
        for path, content in files.items()
    }
    manifest = archive.manifest_of(
        ArchiveKind.methods,
        entries,
        project={"id": str(project_id), "name": lock.project},
        version=declared.version,
        commit=declared.commit,
        **{
            name: getattr(declared, name).model_dump(by_alias=True)
            for name in ("bundle", "cases", "lock")
        },
    )
    digest = hashlib.sha256(manifest).hexdigest()
    same = (
        await session.execute(
            select(MethodRelease).where(
                MethodRelease.org_id == org_id,
                MethodRelease.person_id == actor_id,
                MethodRelease.manifest_sha256 == digest,
                MethodRelease.emptied_why.is_distinct_from(Emptied.expired),
            )
        )
    ).scalar_one_or_none()
    if same is not None:
        _refuse_emptied(same)
        return same
    new = [digests[sha] for sha in digests.keys() - stored]
    await _refuse_over_the_day(session, mine, sum(len(c.data) for c in new))
    release = MethodRelease(
        id=uuid.uuid4(),
        org_id=org_id,
        person_id=actor_id,
        project_id=project_id,
        declared_version=declared.version,
        declared_commit=declared.commit,
        manifest=manifest,
        manifest_sha256=digest,
        file_count=len(files),
        byte_count=size,
    )
    session.add(release)
    await session.flush()
    whose = {"org_id": org_id, "person_id": actor_id}
    for content in new:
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
                "executable": content.executable,
                "secret_example": path in examples,
                "note_id": composed[path].source.note if path in composed else None,
            }
            for path, content in files.items()
        ],
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=release.id,
        action="built",
        diff={"manifest_sha256": digest, "files": len(files), "bytes": size},
    )
    return release


async def _refuse_over_the_day(session: AsyncSession, mine: Any, coming: int) -> None:
    """The bytes a person's agents may lay down here in a day, counted once
    each is stored: the same file in two releases is one."""
    limit = get_settings().method_release_daily_bytes
    kept = (
        await session.execute(
            select(text("coalesce(sum(octet_length(data)), 0)::bigint"))
            .select_from(MethodBlob)
            .where(*mine, MethodBlob.created_at > text("now() - interval '1 day'"))
        )
    ).scalar_one()
    if kept + coming > limit:
        raise QuotaExceededError(MessageCode.METHODS_DAILY_BYTES, limit=limit)


# --- reading a release -----------------------------------------------------------


async def get(session: AsyncSession, *, release_id: uuid.UUID) -> MethodRelease:
    """A release this session may read: its person's own here, or the active one."""
    release = await session.get(MethodRelease, release_id)
    if release is None:
        raise NotFoundError(MessageCode.METHODS_RELEASE_NOT_FOUND)
    return release


async def manifest_bytes(session: AsyncSession, release: MethodRelease) -> bytes:
    """The bytes the person approved, as they were written."""
    manifest = (
        await session.execute(select(MethodRelease.manifest).where(MethodRelease.id == release.id))
    ).scalar_one()
    if manifest is None:
        await session.refresh(release)
        _refuse_emptied(release)
        raise AssertionError("a release without its manifest says why")  # the table's check
    return manifest


def _refuse_emptied(release: MethodRelease) -> None:
    if release.emptied_why == Emptied.withdrawn:
        raise ConflictError(MessageCode.METHODS_WITHDRAWN)
    if release.emptied_why == Emptied.expired:
        raise ConflictError(MessageCode.METHODS_EXPIRED, version=release.declared_version)


async def files_of(session: AsyncSession, release_id: uuid.UUID) -> list[MethodReleaseFile]:
    return list(
        (
            await session.execute(
                select(MethodReleaseFile)
                .where(MethodReleaseFile.release_id == release_id)
                .order_by(MethodReleaseFile.path)
            )
        ).scalars()
    )


async def contents(session: AsyncSession, release: MethodRelease) -> dict[str, Content]:
    """The files of a release with their bytes, each checked against its
    digest: what is served is what was approved, or nothing is."""
    rows = await session.execute(
        select(
            MethodReleaseFile.path,
            MethodReleaseFile.executable,
            MethodReleaseFile.sha256,
            MethodBlob.data,
        )
        .join(
            MethodBlob,
            tuple_(MethodBlob.org_id, MethodBlob.person_id, MethodBlob.sha256)
            == tuple_(
                MethodReleaseFile.org_id, MethodReleaseFile.person_id, MethodReleaseFile.sha256
            ),
        )
        .where(MethodReleaseFile.release_id == release.id)
    )
    out: dict[str, Content] = {}
    for path, executable, sha, data in rows.all():
        out[path] = Content(data, executable)
        if out[path].sha256 != sha:
            raise ConflictError(MessageCode.METHODS_CONTENT_DIFFERS, path=path)
    if len(out) != release.file_count:
        raise ConflictError(MessageCode.METHODS_DIGEST_DIFFERS)
    return out


async def pack(session: AsyncSession, release: MethodRelease) -> bytes:
    manifest = await manifest_bytes(session, release)
    return await asyncio.to_thread(archive.pack, manifest, await contents(session, release))


class Change(enum.StrEnum):
    added = "added"
    removed = "removed"
    changed = "changed"


@dataclass(frozen=True, slots=True)
class PartChange:
    id: uuid.UUID
    change: Change


@dataclass(frozen=True, slots=True)
class FileChange:
    path: str
    change: Change
    executable: bool
    size: int
    note_id: uuid.UUID | None
    #: For a file from a note on both sides, the parts that differ.
    parts: tuple[PartChange, ...] = ()


@dataclass(frozen=True, slots=True)
class Diff:
    """What a release changes against another, or against nothing. What a rule
    in it says is not looked at."""

    files: tuple[FileChange, ...] = ()
    #: The declared examples of a secret the other release does not declare.
    new_examples: frozenset[str] = field(default_factory=frozenset)
    examples: int = 0

    @property
    def executables(self) -> int:
        return sum(1 for f in self.files if f.executable)


async def diff(
    session: AsyncSession, release: MethodRelease, against: MethodRelease | None
) -> Diff:
    now = {f.path: f for f in await files_of(session, release.id)}
    was = {f.path: f for f in await files_of(session, against.id)} if against is not None else {}
    parts_now = _parts(await manifest_bytes(session, release))
    parts_was = _parts(await manifest_bytes(session, against)) if against is not None else {}
    out: list[FileChange] = []
    for path in sorted(now.keys() | was.keys()):
        new, old = now.get(path), was.get(path)
        shown = new or old
        assert shown is not None  # noqa: S101  # one of the two holds the path
        if new is not None and old is not None:
            if (new.sha256, new.executable) == (old.sha256, old.executable):
                continue
            change = Change.changed
        else:
            change = Change.removed if new is None else Change.added
        out.append(
            FileChange(
                path=path,
                change=change,
                executable=shown.executable or bool(old and old.executable),
                size=shown.size,
                note_id=shown.note_id,
                parts=_part_changes(parts_was.get(path), parts_now.get(path)),
            )
        )
    examples = {(f.path, f.sha256) for f in now.values() if f.secret_example}
    before = {(f.path, f.sha256) for f in was.values() if f.secret_example}
    return Diff(tuple(out), frozenset(p for p, _ in examples - before), len(examples))


class _ManifestPart(_Data):
    id: uuid.UUID
    sha256: str


class _ManifestNote(_Data):
    parts: list[_ManifestPart]


class _ManifestFile(_Data):
    path: str
    note: _ManifestNote | None = None


class _Manifest(_Data):
    files: list[_ManifestFile]


def _parts(manifest: bytes) -> dict[str, dict[uuid.UUID, str]]:
    read = _Manifest.model_validate_json(manifest)
    return {f.path: {p.id: p.sha256 for p in f.note.parts} for f in read.files if f.note}


def _part_changes(
    was: Mapping[uuid.UUID, str] | None, now: Mapping[uuid.UUID, str] | None
) -> tuple[PartChange, ...]:
    if was is None or now is None:
        return ()
    added = (PartChange(p, Change.added) for p in now if p not in was)
    removed = (PartChange(p, Change.removed) for p in was if p not in now)
    changed = (PartChange(p, Change.changed) for p in now if p in was and was[p] != now[p])
    return (*changed, *added, *removed)


# --- who receives which ----------------------------------------------------------


class NoBundle(enum.StrEnum):
    """Why no release answers."""

    never_activated = "never_activated"
    stopped = "stopped"
    withdrawn = "withdrawn"


@dataclass(frozen=True, slots=True)
class Bundle:
    release: MethodRelease | None
    #: The activation it answers by, or the last one there was.
    activation: MethodActivation | None
    why_none: NoBundle | None = None


#: Callers that act for no person: what they do is a machine's or a provider's.
_NO_PERSON: Final = frozenset(
    {"issuer_api", "payment_connector", "ingest_connector", "user_report"}
)


async def bundle_for(session: AsyncSession) -> Bundle:
    """The bundle that answers this session (module docstring), or why none
    does. It takes nothing but the session: who asks is not the caller's to
    say. A caller that acts for no person is refused."""
    if (await caller_svc.current(session)).kind in _NO_PERSON or (
        await session.execute(text("SELECT method_person()"))
    ).scalar_one() is None:
        raise ForbiddenError(MessageCode.METHODS_NO_PERSON)
    last = (
        await session.execute(
            select(MethodActivation)
            .where(MethodActivation.person_id == text("(SELECT method_person())"))
            .order_by(MethodActivation.ended_at.desc().nulls_first())
            .limit(1)
        )
    ).scalar_one_or_none()
    if last is None:
        return Bundle(None, None, NoBundle.never_activated)
    if last.ended_at is not None:
        withdrawn = last.end_reason == ActivationEnd.withdrawn
        return Bundle(None, last, NoBundle.withdrawn if withdrawn else NoBundle.stopped)
    return Bundle(await get(session, release_id=last.release_id), last)


async def active_release(session: AsyncSession) -> MethodRelease | None:
    return (await bundle_for(session)).release


# --- activating --------------------------------------------------------------------


async def refuse_unless_the_same(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    release_id: uuid.UUID,
    manifest_sha256: str,
    replaces: uuid.UUID | None,
) -> MethodRelease:
    """The release an activation names, if it is still the one that was read:
    its manifest has this digest, and the activation it would replace is still
    the one open. The diff a person read is against that one."""
    release = await get(session, release_id=release_id)
    if release.org_id != org_id:
        # The one active here may be another workspace's: read, not activated.
        raise NotFoundError(MessageCode.METHODS_RELEASE_NOT_FOUND)
    _refuse_emptied(release)
    await refuse_personal(session, org_id)
    if release.manifest_sha256 != manifest_sha256:
        raise ConflictError(MessageCode.METHODS_DIGEST_DIFFERS)
    bundle = await bundle_for(session)
    now = bundle.activation.id if bundle.release is not None and bundle.activation else None
    if now != replaces:
        raise ConflictError(MessageCode.METHODS_ACTIVE_CHANGED)
    if bundle.release is not None and bundle.release.id == release.id:
        raise ConflictError(MessageCode.METHODS_ALREADY_ACTIVE)
    return release


async def activate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    release_id: uuid.UUID,
    manifest_sha256: str,
    replaces: uuid.UUID | None,
) -> MethodActivation:
    """Give the person's sessions and machines this release, in every
    workspace. Theirs alone to do, in their own session: the database holds it
    (``method_activations_by_the_person``), and the day a class of acts can be
    delegated (task 8a35f199) that is the check to widen."""
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    await _serial(session, org_id)
    release = await refuse_unless_the_same(
        session,
        org_id=org_id,
        release_id=release_id,
        manifest_sha256=manifest_sha256,
        replaces=replaces,
    )
    manifest = await manifest_bytes(session, release)
    if hashlib.sha256(manifest).hexdigest() != manifest_sha256:
        raise ConflictError(MessageCode.METHODS_CONTENT_DIFFERS, path=archive.MANIFEST)
    held = await contents(session, release)
    listed = {f.path: f.sha256 for f in _Digests.model_validate_json(manifest).files}
    if listed != {path: c.sha256 for path, c in held.items()}:
        raise ConflictError(MessageCode.METHODS_DIGEST_DIFFERS)
    v4_bundle = _v4_bundle_from_files(held)
    if v4_bundle is not None:
        await methods_budget.validate_release_bytes(
            session, person_id=actor_id, bundle_bytes=v4_bundle
        )
    if replaces is not None:
        await _end(session, replaces, ActivationEnd.replaced)
    activation = MethodActivation(
        id=uuid.uuid4(), release_id=release.id, org_id=release.org_id, person_id=actor_id
    )
    try:
        async with session.begin_nested():
            session.add(activation)
            await session.flush()
    except IntegrityError as exc:
        # Another answer opened one meanwhile, from another workspace: the
        # lock above is this workspace's.
        raise ConflictError(MessageCode.METHODS_ACTIVE_CHANGED) from exc
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=release.id,
        action="activated",
        diff={"manifest_sha256": manifest_sha256, "replaces": str(replaces) if replaces else None},
    )
    return activation


class _Digested(_Data):
    path: str
    sha256: str


class _Digests(_Data):
    files: list[_Digested]


def _v4_bundle_bytes(declared: Declared, files: Mapping[str, Content]) -> bytes | None:
    """Return ``bundle.json`` bytes for schema-4 bundles, refuse >4, skip <4."""
    schema_num = declared.bundle.schema_number
    if schema_num > 4:
        raise UnprocessableError(
            MessageCode.METHODS_FILE_INVALID,
            path=declared.bundle.path,
            field="schema",
            reason=f"unsupported bundle schema {schema_num} (max supported: 4)",
        )
    if schema_num != 4:
        return None
    bundle_content = files.get(declared.bundle.path)
    if bundle_content is None:
        raise UnprocessableError(MessageCode.METHODS_FILE_MISSING, path=declared.bundle.path)
    return bundle_content.data


def _v4_bundle_from_files(files: Mapping[str, Content]) -> bytes | None:
    """Return schema-4 ``bundle.json`` bytes from either legacy or source-built releases."""
    if RELEASE_FILE in files:
        declared = _read(Declared, files[RELEASE_FILE].data, RELEASE_FILE)
        return _v4_bundle_bytes(declared, files)
    bundle_content = files.get("bundle.json")
    if bundle_content is None:
        return None
    import json

    try:
        parsed = json.loads(bundle_content.data)
    except ValueError:
        return None
    schema_num = parsed.get("schema") if isinstance(parsed, Mapping) else None
    if isinstance(schema_num, int) and schema_num > 4:
        raise UnprocessableError(
            MessageCode.METHODS_FILE_INVALID,
            path="bundle.json",
            field="schema",
            reason=f"unsupported bundle schema {schema_num} (max supported: 4)",
        )
    if schema_num != 4:
        return None
    return bundle_content.data


async def bundle_bytes_for_release(session: AsyncSession, release: MethodRelease) -> bytes | None:
    """Return schema-4 ``bundle.json`` bytes for ``release``, or None if emptied/legacy."""
    if release.emptied_at is not None:
        return None
    held = await contents(session, release)
    return _v4_bundle_from_files(held)


async def measure_if_v4(
    session: AsyncSession,
    release: MethodRelease,
    *,
    budget: methods_budget.PersonBudget,
) -> methods_budget.BundleMeasurementOut | None:
    """Measure a stored schema-4 release using the shared evaluator; None for legacy <4."""
    v4_bundle = await bundle_bytes_for_release(session, release)
    if v4_bundle is None:
        return None
    return methods_budget.measure_bundle(
        v4_bundle,
        server_startup_text=budget.server_startup_text,
    )


async def active_v4_bundle_bytes(session: AsyncSession) -> bytes | None:
    """Return the active release's schema-4 ``bundle.json`` bytes, or None."""
    active_bundle = await bundle_for(session)
    if active_bundle.release is None:
        return None
    return await bundle_bytes_for_release(session, active_bundle.release)


async def _end(session: AsyncSession, activation_id: uuid.UUID, why: ActivationEnd) -> None:
    ended = (
        await session.execute(
            update(MethodActivation)
            .where(MethodActivation.id == activation_id, MethodActivation.ended_at.is_(None))
            .values(ended_at=datetime.datetime.now(datetime.UTC), end_reason=why.value)
            .returning(MethodActivation.id)
            .execution_options(synchronize_session="fetch")
        )
    ).scalar_one_or_none()
    if ended is None:
        raise ConflictError(MessageCode.METHODS_ACTIVE_CHANGED)


async def stop(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, activation_id: uuid.UUID
) -> None:
    """Stop the active release and put none in its place: no session of the
    person's receives methods from here on."""
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    await _end(session, activation_id, ActivationEnd.stopped)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=activation_id,
        action="stopped",
        diff={},
    )


# --- going away --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Holding:
    """What an erasure of these notes would withdraw. Of another person's
    releases only the number is told."""

    releases: int
    active: int
    of_others: int


async def holding(session: AsyncSession, note_ids: Iterable[uuid.UUID]) -> Holding:
    row = (
        await session.execute(
            text(
                "SELECT releases, active, of_others"
                " FROM method_releases_holding(CAST(:notes AS uuid[]))"
            ),
            {"notes": [str(n) for n in note_ids]},
        )
    ).one()
    return Holding(row.releases, row.active, row.of_others)


async def withdraw_erased(session: AsyncSession) -> int:
    """Withdraw every release of the workspace that holds a note this
    transaction declared for its erasure and has deleted, whoever the release
    is of (``method_releases_withdraw``, migration 0141)."""
    return int((await session.execute(text("SELECT method_releases_withdraw()"))).scalar_one())


async def expire(session: AsyncSession) -> int:
    """Take away the releases of this workspace past their time: whole when
    nobody activated them, and all but the row and its activations when
    somebody did (``method_releases_expire``)."""
    settings = get_settings()
    return int(
        (
            await session.execute(
                text("SELECT method_releases_expire(:unused, :ended)"),
                {
                    "unused": settings.method_release_unused_days,
                    "ended": settings.method_release_retention_days,
                },
            )
        ).scalar_one()
    )
