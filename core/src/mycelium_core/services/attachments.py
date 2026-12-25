"""Attachments on notes / tasks: upload, list (metadata), read, delete.

Pluggable storage (``attachment_store.py``): the DEFAULT ``pg`` backend
keeps the bytes in the ``attachments.data`` BYTEA column (atomic with
the row, no object store -- the original co-tenant design, byte-for-
byte unchanged); the ``s3`` backend offloads the bytes to an object
store and the row carries only ``storage_key``. RBAC is member-level
(notes/tasks are member-level, ADR-0001/0017), the parent must exist in
the current org (RLS), the size is capped server-side before the bytes
are persisted, and the filename is sanitised to a safe basename. The
MIME type is taken from the client content-type and normalised; an
OPTIONAL ``python-magic`` sniff refines it ONLY if the library is
importable (same lesson as the embedder: never hard-require an optional
dependency, fall back to the client mime + an extension allowlist when
libmagic is unavailable). All mutations are audited.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.attachment_store import (
    AttachmentStreamTooLarge,
    PgAttachmentStore,
    StreamingAttachmentStore,
    get_attachment_store,
)
from mycelium_core.config import get_settings
from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.markdown_inline import md_link
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.membership import Role
from mycelium_core.models.note import Note
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.organization import Organization
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.services import audit, note_lineage
from mycelium_core.services.rbac import require_role

# Fallback when no content-type is supplied and the sniff is
# unavailable: the generic binary type (RFC 2046).
_log = logging.getLogger(__name__)

_DEFAULT_MIME = "application/octet-stream"

# Extension -> mime allowlist used ONLY as the fallback when
# python-magic/libmagic is not importable AND the client did not send a
# usable content-type. It only needs to cover the formats whose stored mime
# the UI keys on (the inline-safe disposition, the eager image thumbnail);
# the broad client-side preview classifier (web attachmentKind.ts) also
# falls back to the extension, so a gap here just means octet-stream, not a
# missing preview. Ambiguous extensions (e.g. ``.ts`` = TypeScript vs MPEG
# transport stream) are deliberately omitted.
_EXT_MIME: dict[str, str] = {
    # images
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    # audio
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/opus",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".weba": "audio/webm",
    ".mid": "audio/midi",
    ".midi": "audio/midi",
    # video
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    # documents
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    # text / data
    ".txt": "text/plain",
    ".log": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".md": "text/markdown",
    ".json": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}


@dataclass(frozen=True)
class AttachmentMeta:
    """List projection: metadata only, NEVER the ``data`` column (the
    list query does not select it, so a large blob is never loaded to
    render a row)."""

    id: uuid.UUID
    note_id: uuid.UUID | None
    task_id: uuid.UUID | None
    filename: str
    mime_type: str
    size_bytes: int
    created_at: datetime
    uploaded_by: uuid.UUID


def markdown_ref(*, attachment_id: uuid.UUID, filename: str, mime_type: str) -> str:
    """The paste-ready reference to an attachment from a note body or a task
    description: an image embed for ``image/*``, a plain link otherwise.

    One place, because two surfaces hand it out: the MCP base64 upload and the
    REST multipart upload an agent reaches through a capability token. Before
    this the REST response carried no reference, and an agent that uploaded
    four PDFs had to build ``[name](/attachments/<id>/download)`` by hand for
    each (2026-11-22). The url is the bearer-auth download route the app
    resolves through authFetch; it is never public. The label is a filename,
    i.e. user data, so it goes through ``md_link``, which escapes it."""
    return md_link(
        filename,
        f"/attachments/{attachment_id}/download",
        image=mime_type.startswith("image/"),
    )


def _sanitize_filename(name: str) -> str:
    """Strip any path (defensive: a multipart filename is attacker
    controlled), keep the basename without control characters, cap at 255
    (the column width).
    Falls back to a stable default if nothing usable remains."""
    base = os.path.basename(name.replace("\\", "/"))
    # Control characters out: NUL is refused by PostgreSQL text (a 500 after
    # the bytes of a streamed upload were already stored), and the rest have
    # no business in a name that is shown and put in a header.
    base = "".join(ch for ch in base if ch >= " " and ch != "\x7f").strip()
    base = base.lstrip(".") or "file"
    return base[:255]


def _sniff_mime(data: bytes) -> str | None:
    """Best-effort content sniff. ``python-magic`` is OPTIONAL and not a
    declared dependency: if it (or libmagic) is missing we return None
    and the caller falls back to the client mime / extension allowlist.
    Never raises for a missing optional dep (embedder lesson)."""
    try:
        import magic  # type: ignore[import-not-found,import-untyped,unused-ignore]
    except Exception:  # pragma: no cover - optional dep absent in CI
        return None
    try:
        sniffed = magic.from_buffer(data, mime=True)  # pragma: no cover
    except Exception:  # pragma: no cover - libmagic runtime failure
        return None
    return sniffed or None  # pragma: no cover


# RFC 6838 restricted-name, both halves.
_MIME_RE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}")

# How much of a streamed body is read ahead to sniff its type: libmagic
# decides on the first few KB for the formats it knows.
_SNIFF_BYTES = 8192


async def _peek(chunks: AsyncIterator[bytes], n: int) -> tuple[bytes, AsyncIterator[bytes]]:
    """Read at least ``n`` bytes of a stream (or all of it, if shorter) and
    return them with a stream that yields everything from the start."""
    it = chunks.__aiter__()
    taken: list[bytes] = []
    size = 0
    while size < n:
        try:
            chunk = await it.__anext__()
        except StopAsyncIteration:
            break
        taken.append(chunk)
        size += len(chunk)

    async def replay() -> AsyncIterator[bytes]:
        for chunk in taken:
            yield chunk
        async for chunk in it:
            yield chunk

    return b"".join(taken), replay()


def _resolve_mime(*, filename: str, client_mime: str | None, data: bytes) -> str:
    """Trust the client content-type but normalise it; refine with an
    optional sniff when available; otherwise fall back to the extension
    allowlist, then the generic binary type."""
    sniffed = _sniff_mime(data)
    if sniffed:
        return sniffed[:160]
    if client_mime:
        mt = client_mime.split(";")[0].strip().lower()
        # A declared type that is not a well-formed ``type/subtype`` within
        # the column width is no type at all: it falls through to the
        # extension, never to a truncated string that names something else.
        if mt and mt != _DEFAULT_MIME and len(mt) <= 160 and _MIME_RE.fullmatch(mt):
            return mt
    # Reached only when the client mime is absent or the generic binary
    # type, so the ext allowlist (or the generic fallback) decides.
    _, ext = os.path.splitext(filename.lower())
    return _EXT_MIME.get(ext, _DEFAULT_MIME)[:160]


def one_parent(*, note_id: uuid.UUID | None, task_id: uuid.UUID | None) -> None:
    """Refuse an attachment that names no parent, or two."""
    if (note_id is None) == (task_id is None):
        raise DomainError(MessageCode.ATTACHMENT_ONE_PARENT)


async def _assert_parent(
    session: AsyncSession,
    *,
    note_id: uuid.UUID | None,
    task_id: uuid.UUID | None,
) -> None:
    """Exactly one parent, and it must exist in the current org (RLS
    already scopes the SELECT; a soft-deleted parent still accepts
    attachments, mirroring how the work note opens a trashed task)."""
    one_parent(note_id=note_id, task_id=task_id)
    if note_id is not None:
        found = (
            await session.execute(select(Note.id).where(Note.id == note_id))
        ).scalar_one_or_none()
        if found is None:
            raise NotFoundError(MessageCode.NOTE_NOT_FOUND)
    else:
        found = (
            await session.execute(select(Task.id).where(Task.id == task_id))
        ).scalar_one_or_none()
        if found is None:
            raise NotFoundError(MessageCode.TASK_NOT_FOUND)


async def _resolve_client_tag_id(
    session: AsyncSession,
    *,
    task_id: uuid.UUID | None,
    note_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """The client tag (UUID) the parent belongs to, or None.

    A task / note carries a client either directly (a ``client`` tag) or
    via its project (a ``project`` tag whose ProjectProfile.client_tag_id
    points at the client). The first match wins; both queries are RLS-
    scoped so they only see the current org's rows. Returns None when
    the parent has no client/project tag (-> stored under .../misc).
    """
    if task_id is not None:
        # Direct client tag on the task?
        row = (
            await session.execute(
                select(Tag.id)
                .join(TaskTag, TaskTag.tag_id == Tag.id)
                .where(TaskTag.task_id == task_id, Tag.kind == TagKind.client)
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is not None:
            return row
        # Project tag -> ProjectProfile.client_tag_id ?
        row = (
            await session.execute(
                select(ProjectProfile.client_tag_id)
                .join(TaskTag, TaskTag.tag_id == ProjectProfile.tag_id)
                .where(TaskTag.task_id == task_id, ProjectProfile.client_tag_id.is_not(None))
                .limit(1)
            )
        ).scalar_one_or_none()
        return row
    if note_id is not None:
        row = (
            await session.execute(
                select(Tag.id)
                .join(NoteTag, NoteTag.tag_id == Tag.id)
                .where(NoteTag.note_id == note_id, Tag.kind == TagKind.client)
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is not None:
            return row
        row = (
            await session.execute(
                select(ProjectProfile.client_tag_id)
                .join(NoteTag, NoteTag.tag_id == ProjectProfile.tag_id)
                .where(NoteTag.note_id == note_id, ProjectProfile.client_tag_id.is_not(None))
                .limit(1)
            )
        ).scalar_one_or_none()
        return row
    return None


def _build_storage_key(
    *,
    org_id: uuid.UUID,
    client_tag_id: uuid.UUID | None,
    parent_kind: str,  # "tasks" | "notes"
    parent_id: uuid.UUID,
    attachment_id: uuid.UUID,
    filename: str,
) -> str:
    """Hierarchical S3 key. All material related to a client lives under
    one folder (``org/<org>/client/<client_uid>/...``) so opening a
    client folder surfaces everything at a glance; orphan attachments
    (no client / no project tag) go under ``org/<org>/misc/...``.

    The filename is appended for human browsing (the bucket UI shows it),
    and was already sanitised upstream (``_sanitize_filename``)."""
    if client_tag_id is None:
        return f"org/{org_id}/misc/{attachment_id}/{filename}"
    return (
        f"org/{org_id}/client/{client_tag_id}/{parent_kind}/{parent_id}/{attachment_id}/{filename}"
    )


# JSONB key of the per-workspace, admin-tunable buffered-attachment cap
# (bytes) in ``Organization.settings``. Absent => the config default.
MAX_BYTES_KEY = "attachment_max_bytes"


async def effective_max_bytes(session: AsyncSession, org_id: uuid.UUID) -> int:
    """The buffered-attachment size cap in force for this workspace: the
    per-org override from the settings bag if set and valid, else the
    config default, in either case clamped to ``[1, ceiling]`` so an
    admin (or a stale/garbage value) can never push the in-memory
    buffered path past the hard ceiling. Missing/malformed => the
    (clamped) default, never an exception."""
    cfg = get_settings()
    ceiling = cfg.attachment_max_bytes_ceiling
    default = min(cfg.attachment_max_bytes, ceiling)
    row = await session.execute(select(Organization.settings).where(Organization.id == org_id))
    bag = row.scalar_one_or_none() or {}
    raw = bag.get(MAX_BYTES_KEY)
    if raw is None:
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    if val <= 0:
        return default
    return min(val, ceiling)


async def add_attachment(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    filename: str,
    mime_type: str | None,
    data: bytes,
) -> Attachment:
    """Store a file on a note XOR a task. Member-level. The size is
    enforced against the workspace's effective cap (``effective_max_bytes``)
    BEFORE the row is added; the filename is sanitised; the mime is
    normalised."""
    await require_role(session, org_id, actor_id, Role.member)
    await _assert_parent(session, note_id=note_id, task_id=task_id)
    if note_id is not None:
        await note_lineage.hold_note(session, note_id)
    max_bytes = await effective_max_bytes(session, org_id)
    if len(data) > max_bytes:
        raise DomainError(MessageCode.ATTACHMENT_TOO_LARGE)
    safe_name = _sanitize_filename(filename)
    resolved_mime = _resolve_mime(filename=safe_name, client_mime=mime_type, data=data)
    store = get_attachment_store(get_settings())
    is_pg = isinstance(store, PgAttachmentStore)
    att = Attachment(
        org_id=org_id,
        note_id=note_id,
        task_id=task_id,
        filename=safe_name,
        mime_type=resolved_mime,
        size_bytes=len(data),
        # pg backend: bytes in the row, exactly as before this seam.
        # s3 backend: data stays NULL; storage_key is set after flush
        # (the key is the attachment id, only known once generated).
        data=data if is_pg else None,
        uploaded_by=actor_id,
    )
    session.add(att)
    await session.flush()
    if not is_pg:
        # Hierarchical S3 key: opens a client's folder to find tasks/,
        # notes/, invoicing/ side by side. Orphans (no client) go under
        # .../misc/. The key is computed AFTER the row exists because the
        # attachment_id is part of the path.
        client_tag_id = await _resolve_client_tag_id(session, task_id=task_id, note_id=note_id)
        parent_kind = "tasks" if task_id is not None else "notes"
        # _assert_parent enforces task_id XOR note_id, so one of the two
        # is set here; fall back to the attachment id (impossible at
        # runtime) only to keep the type checker satisfied.
        parent_id = task_id or note_id or att.id
        key = _build_storage_key(
            org_id=org_id,
            client_tag_id=client_tag_id,
            parent_kind=parent_kind,
            parent_id=parent_id,
            attachment_id=att.id,
            filename=safe_name,
        )
        await store.put(key, data, resolved_mime)
        att.storage_key = key
        await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="attachment",
        entity_id=att.id,
        action="create",
    )
    return att


def streaming_store() -> StreamingAttachmentStore | None:
    """The active store if it takes an upload chunk by chunk, else None.
    The one place this is decided: the streaming upload refuses without
    it, and the agent upload capability reads it to choose between the
    streaming route and the buffered multipart one, so the route an agent
    is handed is always one the server will accept."""
    store = get_attachment_store(get_settings())
    return store if isinstance(store, StreamingAttachmentStore) else None


async def stream_attachment(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    filename: str,
    mime_type: str | None,
    chunks: AsyncIterator[bytes],
) -> Attachment:
    """Store a large file by STREAMING the body through the backend to S3 in
    chunks (the gateway model: the client never touches S3, and the whole
    file is never buffered nor written locally). Token-free for the caller
    (the bytes arrive over HTTP, not in a tool call). Member-level; requires
    the s3 backend; ``attachment_stream_max_bytes`` is enforced
    incrementally (an oversize body is aborted mid-stream)."""
    await require_role(session, org_id, actor_id, Role.member)
    await _assert_parent(session, note_id=note_id, task_id=task_id)
    store = streaming_store()
    if store is None:
        raise DomainError(MessageCode.ATTACHMENT_STREAM_UNSUPPORTED)
    safe_name = _sanitize_filename(filename)
    # The same type policy as the buffered path, sniffing the head of the
    # stream: everything that can make the row unwritable is settled here,
    # before a byte reaches the store.
    head, chunks = await _peek(chunks, _SNIFF_BYTES)
    resolved_mime = _resolve_mime(filename=safe_name, client_mime=mime_type, data=head)
    attachment_id = uuid.uuid4()
    client_tag_id = await _resolve_client_tag_id(session, task_id=task_id, note_id=note_id)
    parent_kind = "tasks" if task_id is not None else "notes"
    parent_id = task_id or note_id or attachment_id
    key = _build_storage_key(
        org_id=org_id,
        client_tag_id=client_tag_id,
        parent_kind=parent_kind,
        parent_id=parent_id,
        attachment_id=attachment_id,
        filename=safe_name,
    )
    try:
        size = await store.stream_put(
            key,
            resolved_mime,
            chunks,
            max_bytes=get_settings().attachment_stream_max_bytes,
        )
    except AttachmentStreamTooLarge as exc:
        raise DomainError(MessageCode.ATTACHMENT_TOO_LARGE) from exc
    att = Attachment(
        id=attachment_id,
        org_id=org_id,
        note_id=note_id,
        task_id=task_id,
        filename=safe_name,
        mime_type=resolved_mime,
        size_bytes=size,
        data=None,
        storage_key=key,
        uploaded_by=actor_id,
    )
    try:
        # Held here and not at the start: an upload can last minutes, and an
        # erasure of the note would wait for all of them.
        if note_id is not None:
            await note_lineage.hold_note(session, note_id)
        session.add(att)
        await session.flush()
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="attachment",
            entity_id=att.id,
            action="create",
        )
    except BaseException:
        # The row will not exist, so neither may the object: a rolled-back
        # write leaves a single-use token unspent, and without this each
        # retry would store another file nobody can reach or delete. What
        # this does not cover is a failure of the COMMIT, which happens after
        # this function returns; that leaves an object without a row.
        try:
            await store.delete(key)
        except Exception:
            # The key ends in the file name, which can be personal data, so the
            # log names the ids it is built from instead.
            _log.exception(
                "orphan attachment object left after a failed write: org=%s %s=%s attachment=%s",
                org_id,
                parent_kind,
                parent_id,
                attachment_id,
            )
        raise
    return att


async def list_attachments(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    note_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
) -> list[AttachmentMeta]:
    """Metadata for a parent's attachments, newest first. The query
    selects only the metadata columns: the ``data`` BYTEA is NEVER
    loaded here (no large blob fetched to render a list)."""
    stmt = select(
        Attachment.id,
        Attachment.note_id,
        Attachment.task_id,
        Attachment.filename,
        Attachment.mime_type,
        Attachment.size_bytes,
        Attachment.created_at,
        Attachment.uploaded_by,
    )
    if note_id is not None:
        stmt = stmt.where(Attachment.note_id == note_id)
    if task_id is not None:
        stmt = stmt.where(Attachment.task_id == task_id)
    stmt = stmt.order_by(Attachment.created_at.desc())
    rows = (await session.execute(stmt)).all()
    return [
        AttachmentMeta(
            id=r.id,
            note_id=r.note_id,
            task_id=r.task_id,
            filename=r.filename,
            mime_type=r.mime_type,
            size_bytes=r.size_bytes,
            created_at=r.created_at,
            uploaded_by=r.uploaded_by,
        )
        for r in rows
    ]


async def get_attachment(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    attachment_id: uuid.UUID,
) -> Attachment:
    """Full row (for download). Org-scoped via RLS: an attachment in
    another org is invisible -> NotFoundError. The bytes are fetched via
    ``read_attachment_bytes`` (legacy/pg: the ``data`` column; s3: the
    object store), so the HTTP download is byte-identical either way."""
    att = (
        await session.execute(select(Attachment).where(Attachment.id == attachment_id))
    ).scalar_one_or_none()
    if att is None:
        raise NotFoundError(MessageCode.ATTACHMENT_NOT_FOUND)
    return att


async def read_attachment_bytes(att: Attachment) -> bytes:
    """The file bytes for download, backend-agnostic. Legacy / ``pg``
    rows have them inline in ``data``; ``s3`` rows have ``storage_key``
    set and the bytes in the object store. Returns exactly the bytes
    that were uploaded so the HTTP response is unchanged."""
    if att.storage_key is not None:
        store = get_attachment_store(get_settings())
        return await store.get(att.storage_key)
    if att.data is None:  # pragma: no cover - defensive: a row with neither
        raise NotFoundError(MessageCode.ATTACHMENT_NOT_FOUND)
    return att.data


async def delete_attachment(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    attachment_id: uuid.UUID,
) -> None:
    """Hard-delete (the blob is gone with the row). Member-level,
    org-scoped (RLS); audited."""
    await require_role(session, org_id, actor_id, Role.member)
    att = (
        await session.execute(select(Attachment).where(Attachment.id == attachment_id))
    ).scalar_one_or_none()
    if att is None:
        raise NotFoundError(MessageCode.ATTACHMENT_NOT_FOUND)
    # s3 backend: drop the object too, else the row goes but the bytes
    # leak in the bucket. Done before the row delete so a store failure
    # aborts the whole unit of work (no orphaned object, no lost row).
    # pg backend: the bytes are in the row and go with it (no-op here).
    if att.storage_key is not None:
        store = get_attachment_store(get_settings())
        await store.delete(att.storage_key)
    await session.delete(att)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="attachment",
        entity_id=attachment_id,
        action="delete",
    )


__all__: Sequence[str] = (
    "AttachmentMeta",
    "add_attachment",
    "delete_attachment",
    "get_attachment",
    "list_attachments",
    "one_parent",
    "read_attachment_bytes",
)
