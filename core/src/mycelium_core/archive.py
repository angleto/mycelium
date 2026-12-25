"""The archive the server takes in and hands out: files beside a manifest of
their digests (task b2b4f38b).

One container for every export: a release of a person's methods and the notes
it is built from today, a whole workspace later (task a1fab653), whose
manifest will say other things of its files. It is a gzipped tar whose first
member is ``manifest.json``, keys sorted, with a ``kind`` and a ``files`` list
of path, sha256, size and executable bit. What is approved and compared is the
manifest's sha256, which covers every byte of the content; the tar's own is
not one, since another version of the compressor gives other bytes for the
same files.

What is read is not trusted. Only plain files and directories are taken: a
link or a device names something outside the archive. Two paths that differ by
case or by Unicode form alone are refused, because on a Mac they are one file
and the second would write over the first. The limits are in bytes as they
come out of the compressor, so a small upload cannot ask for a large memory.
"""

from __future__ import annotations

import enum
import gzip
import hashlib
import io
import json
import tarfile
import unicodedata
import zlib
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, BinaryIO, Final

from mycelium_core.errors import PayloadTooLargeError, UnprocessableError
from mycelium_core.i18n import MessageCode

MANIFEST: Final = "manifest.json"

#: What a member may add to its own bytes: a header, its padding, and the
#: extended headers of a long name.
_FRAMING: Final = 4096


class ArchiveKind(enum.StrEnum):
    #: The files a lock names, composed from their notes.
    notes = "notes"
    #: A release of a person's methods.
    methods = "methods"


@dataclass(frozen=True, slots=True)
class Limits:
    files: int
    #: The content, once out of the compressor.
    bytes: int


@dataclass(frozen=True, slots=True)
class Content:
    data: bytes
    executable: bool = False

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


class _Bounded(io.RawIOBase):
    """A reader that stops at ``limit`` bytes, whatever the compressor says."""

    def __init__(self, inner: BinaryIO, limit: int) -> None:
        self._inner, self._left, self._limit = inner, limit, limit

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        got = self._inner.read(self._left + 1 if size < 0 else min(size, self._left + 1))
        self._left -= len(got)
        if self._left < 0:
            raise PayloadTooLargeError(MessageCode.ARCHIVE_TOO_BIG, limit=self._limit)
        return got


def refuse_paths(paths: Collection[str]) -> None:
    """Refuse a path that is not a plain relative one, is written in a way
    that is not its own (``./a`` is ``a`` under another name), or meets
    another one on a file system that folds case or Unicode forms."""
    seen: dict[str, str] = {}
    for path in paths:
        pieces = path.split("/")
        if (
            path == MANIFEST
            or len(path) > 1024
            or any(p in ("", ".", "..") for p in pieces)
            # A control character, a backslash, a byte that is not UTF-8.
            or any(ord(c) < 32 or c in "\\\x7f" or 0xD800 <= ord(c) <= 0xDFFF for c in path)
        ):
            raise UnprocessableError(MessageCode.ARCHIVE_PATH_INVALID, path=path)
        if (other := seen.setdefault(_folded(path), path)) != path:
            raise UnprocessableError(MessageCode.ARCHIVE_PATH_CLASH, path=path, other=other)
    for path in paths:
        above = path
        while "/" in above:
            above = above.rpartition("/")[0]
            if (other := seen.get(_folded(above))) is not None:
                raise UnprocessableError(MessageCode.ARCHIVE_PATH_CLASH, path=path, other=other)


def _folded(path: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def unpack(raw: bytes, limits: Limits) -> dict[str, Content]:
    """The files of an uploaded tar, gzipped or not, by path. Never writes to
    disk. Blocking: a caller on the event loop runs it in a thread."""
    out: dict[str, Content] = {}
    held = 0
    source: BinaryIO = io.BytesIO(raw)
    if raw[:2] == b"\x1f\x8b":
        source = gzip.GzipFile(fileobj=source)  # type: ignore[assignment]  # reads as one
    # Unbuffered on purpose: the bound is on what the tar reader asks for.
    bounded = _Bounded(source, limits.bytes + (limits.files + 1) * _FRAMING)
    try:
        with tarfile.open(fileobj=bounded, mode="r|") as tar:  # type: ignore[call-overload]
            for member in tar:
                if member.isdir():
                    continue
                if not member.isfile() or member.issparse():
                    raise UnprocessableError(MessageCode.ARCHIVE_ENTRY_REFUSED, path=member.name)
                if len(out) == limits.files:
                    raise PayloadTooLargeError(
                        MessageCode.ARCHIVE_TOO_MANY_FILES, limit=limits.files
                    )
                held += member.size
                if held > limits.bytes:
                    raise PayloadTooLargeError(MessageCode.ARCHIVE_TOO_BIG, limit=limits.bytes)
                body = tar.extractfile(member)
                # ``tar czf - .`` writes every name with a leading ``./``.
                name = member.name.removeprefix("./")
                if name in out:
                    raise UnprocessableError(MessageCode.ARCHIVE_PATH_CLASH, path=name, other=name)
                data = body.read() if body is not None else b""
                if len(data) != member.size:
                    raise UnprocessableError(MessageCode.ARCHIVE_UNREADABLE)
                out[name] = Content(data, bool(member.mode & 0o111))
    except (tarfile.TarError, zlib.error, EOFError, OSError, UnicodeError, ValueError) as exc:
        raise UnprocessableError(MessageCode.ARCHIVE_UNREADABLE) from exc
    refuse_paths(out)
    return out


def manifest_of(kind: ArchiveKind, files: Mapping[str, Mapping[str, Any]], **said: Any) -> bytes:
    """The manifest's bytes. ``files`` by path, each with what the archive's
    kind says of it beside what every kind does."""
    listed = [{"path": path, **files[path]} for path in sorted(files)]
    whole = {"format": 1, "kind": kind.value, **said, "files": listed}
    return json.dumps(whole, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def entry(content: Content) -> dict[str, Any]:
    return {
        "sha256": content.sha256,
        "bytes": len(content.data),
        "executable": content.executable,
    }


def pack(manifest: bytes, files: Mapping[str, Content]) -> bytes:
    """The archive: the manifest first, then the files in the order of their
    paths, with no name, date or owner of the machine that wrote it.
    Blocking, like :func:`unpack`."""
    out = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w|", format=tarfile.PAX_FORMAT) as tar,
    ):
        _add(tar, MANIFEST, Content(manifest))
        for path in sorted(files):
            _add(tar, path, files[path])
    return out.getvalue()


def _add(tar: tarfile.TarFile, path: str, content: Content) -> None:
    info = tarfile.TarInfo(path)
    info.size = len(content.data)
    info.mode = 0o755 if content.executable else 0o644
    tar.addfile(info, io.BytesIO(content.data))
