"""The files a call touched (docs/adr/0134, decision 2): a field of the call,
computed by the adapter, never an event of its own."""

from __future__ import annotations

import enum
from dataclasses import dataclass


class Basis(enum.StrEnum):
    """What the files of a call were read from."""

    #: The arguments of a file tool, which name them.
    ARGUMENTS = "arguments"
    #: The tree as it was before the command, compared with it after.
    TREE = "tree"
    #: The command's text alone: what it names, not what it changed.
    COMMAND = "command"


@dataclass(frozen=True, slots=True)
class TouchedFile:
    #: Absolute.
    path: str
    written: bool


@dataclass(frozen=True, slots=True)
class Touched:
    """The files of one call, and what could not be told of them.

    ``unread`` empty means that everything was read. A call whose files are
    not known is not a call that touched none, so whoever reads ``files``
    has to look at both."""

    files: tuple[TouchedFile, ...] = ()
    basis: Basis = Basis.ARGUMENTS
    unread: tuple[str, ...] = ()


#: A call of a tool that opens no file by itself.
NOTHING = Touched()
