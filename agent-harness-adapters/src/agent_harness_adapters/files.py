"""The files a call touched (docs/adr/0134, decision 2): a field of the call,
computed by the adapter, never an event of its own."""

from __future__ import annotations

import enum
import json
import os
import time
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple


class Basis(enum.StrEnum):
    """What the files of a call were read from."""

    #: The arguments of a file tool, which name them.
    ARGUMENTS = "arguments"
    #: The tree as it was before the command, compared with it after.
    TREE = "tree"
    #: The command's text alone: what it names, not what it changed.
    COMMAND = "command"


class TouchedFile(NamedTuple):
    #: Absolute.
    path: str
    written: bool


class Touched(NamedTuple):
    """The files of one call, and what could not be told of them.

    ``unread`` empty means that everything was read. A call whose files are
    not known is not a call that touched none, so whoever reads ``files``
    has to look at both."""

    files: tuple[TouchedFile, ...] = ()
    basis: Basis = Basis.ARGUMENTS
    unread: tuple[str, ...] = ()


#: A call of a tool that opens no file by itself.
NOTHING = Touched()


# ---------------------------------------------------------------------------
# File tools
# ---------------------------------------------------------------------------


def named(value: Any, cwd: str, *, written: bool) -> Touched:
    """The file a file tool names in its arguments."""
    if not isinstance(value, str) or not value:
        return Touched(unread=("the tool names no file in its arguments",))
    return Touched((TouchedFile(_absolute(value, cwd), written),))


def _absolute(path: str, cwd: str) -> str:
    return os.path.normpath(os.path.join(cwd or os.getcwd(), os.path.expanduser(path)))


def of_patch(patch: Any, cwd: str, *, written: bool) -> Touched:
    """The files of a patch in the form ``apply_patch`` takes, where a line
    names each file it adds, updates, deletes or moves to."""
    marks = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")
    lines = patch.splitlines() if isinstance(patch, str) else []
    found = [line[len(m) :].strip() for line in lines for m in marks if line.startswith(m)]
    if not found:
        return Touched(unread=("the patch names no file",))
    return Touched(tuple(TouchedFile(_absolute(p, cwd), written) for p in dict.fromkeys(found)))


# ---------------------------------------------------------------------------
# Shell commands
# ---------------------------------------------------------------------------


def of_command(command: Any, cwd: str, before: Mapping[str, Any] | None) -> Touched:
    """The files a shell command touched: those that changed between
    ``before`` and now, and those its text names.

    Neither is read yet. Until it is, every command says so, and none passes
    for one that touched nothing."""
    del command, cwd, before
    return Touched(basis=Basis.COMMAND, unread=("the files of a shell command are not read yet",))


def tree(cwd: str) -> Mapping[str, Any] | None:
    """What :func:`of_command` compares a tree with. None: not taken."""
    del cwd
    return None


class Kept(NamedTuple):
    """What the process that sees a call asked leaves for the one that sees it
    settled: the directory the command started in, which the host may not
    tell at its end, and the tree as it was. One small file for a call, in a
    directory the caller names; :meth:`take` removes it."""

    directory: str

    def put(self, call: str, cwd: str) -> None:
        record = json.dumps({"cwd": cwd, "tree": tree(cwd)}, default=str)
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        fd = os.open(self._path(call), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(record)
        self.sweep()

    def take(self, call: str) -> dict[str, Any] | None:
        """None: nothing was left, or it does not read, because the process
        that was writing it was stopped."""
        path = self._path(call)
        try:
            with open(path, encoding="utf-8") as f:
                record = json.load(f)
            os.unlink(path)
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    def sweep(self, *, older_than_s: float = 86_400.0) -> None:
        """Drop what no call came back for: one refused, or a session that
        died. Never raises."""
        limit = time.time() - older_than_s
        try:
            for entry in os.scandir(self.directory):
                if entry.stat().st_mtime < limit:
                    os.unlink(entry.path)
        except OSError:
            return

    def _path(self, call: str) -> str:
        # Deferred import: only a shell call keeps anything.
        import hashlib

        name = hashlib.sha256(call.encode("utf-8", "surrogatepass")).hexdigest()[:32]
        return os.path.join(self.directory, f"{name}.json")


def shell_call(
    command: Any, cwd: str, key: str, keep: Kept | None
) -> tuple[Callable[[], Touched], Callable[[], None] | None]:
    """How a shell call finds its files, and how it keeps what it needs for
    that before it runs."""

    def find() -> Touched:
        before = keep.take(key) if keep is not None else None
        started = str((before or {}).get("cwd") or cwd)
        return of_command(command, started, (before or {}).get("tree"))

    return find, (lambda: keep.put(key, cwd)) if keep is not None else None
