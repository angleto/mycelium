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
    """The files a shell command touched: those its text names, and (when
    ``before`` holds a snapshot from :func:`tree`) those that changed on disk
    between ``before`` and now."""
    if not isinstance(command, str) or not command.strip():
        return Touched(basis=Basis.COMMAND, unread=("the call names no command",))
    if not cwd or not os.path.isdir(cwd):
        return Touched(basis=Basis.COMMAND, unread=(f"directory does not exist: {cwd}",))
    from pathlib import Path

    from agent_harness_adapters import _shell_files

    resolved = Path(cwd).resolve()
    top = _shell_files.repo_root(resolved)
    root = top or resolved
    cmd_files, unread = _shell_files.shell_files(command, root)
    found: dict[str, bool] = {}
    for path, written in cmd_files:
        key = str(path)
        found[key] = found.get(key, False) or written
    basis = Basis.COMMAND
    if before is not None:
        after = _shell_files.tree_state(top) if top is not None else None
        if after is not None:
            basis = Basis.TREE
            for path in _shell_files.tree_writes(dict(before), after):
                found[str(path)] = True
        else:
            unread.append("the tree could not be compared after the command")
    return Touched(
        files=tuple(TouchedFile(p, w) for p, w in sorted(found.items())),
        basis=basis,
        unread=tuple(unread),
    )


def tree(cwd: str) -> Mapping[str, Any] | None:
    """What :func:`of_command` compares a tree with. None outside a git
    working tree, for a missing directory, or past the time bound."""
    if not cwd or not os.path.isdir(cwd):
        return None
    from pathlib import Path

    from agent_harness_adapters import _shell_files

    return _shell_files.tree_state(Path(cwd).resolve())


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
