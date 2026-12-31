"""What a reader's own record says since it was last read (docs/adr/0134,
decision 6): the texts that reached its context, the answers of its model, its
compactions, the calls that settled, and the hooks the host stopped.

The record is the host's and may hold anything the person or a program said.
Only the bytes added are read, and what leaves here of a text is its digest
and its length."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from typing import Any, NamedTuple

from agent_harness_adapters.delivery import Call, OutputKind

#: The most that is read at one event, from the end. A text whose record is
#: in what is left out counts as not found, and is sent again.
AT_MOST = 16_000_000


class Arrived(NamedTuple):
    """A text a hook gave is in the reader's context."""

    #: None: the host does not say which output it was.
    output: OutputKind | None
    sha256: str
    characters: int


class Stepped(NamedTuple):
    """The model answered. A text sent before this is in the record by now,
    or did not arrive."""

    message: str


class Compacted(NamedTuple):
    """Nearly all of the context is gone. ``kept``: the digests of the texts of
    hooks that are not."""

    kept: tuple[str, ...]


class Seen(NamedTuple):
    """A call that settled, for a run that was stopped before recording it."""

    call: Call


class Cancelled(NamedTuple):
    """The host stopped a hook and dropped what it had printed. The only trace
    of one that was stopped before it could leave any of its own."""

    #: The host's own name of the event.
    event: str
    #: The hook's command as it stands in the settings, whoever's it is: which
    #: are the caller's, only the caller can tell. It may hold a path of the
    #: person's, and is not to be written down.
    command: str


Fact = Arrived | Stepped | Compacted | Seen | Cancelled


class News(NamedTuple):
    #: How far the record was read: what the next reading starts from.
    read_to: int
    #: In the order of the record, which is not that of its times: of 3,472
    #: texts given at a compaction 1,408 have an earlier one than the entry of
    #: the compaction, and all stand after it.
    facts: tuple[Fact, ...] = ()


def digest(text: str) -> str:
    """The name of a text, for whoever sends it and for whoever finds it."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def arrived(output: OutputKind | None, text: str) -> Arrived:
    return Arrived(output, digest(text), len(text))


def read_added(
    path: str, since: int | None, marks: tuple[bytes, ...], tell: Callable[[dict[str, Any]], None]
) -> int | None:
    """Tell ``tell`` every entry added to a file of JSON lines after ``since``
    that holds one of ``marks``, in order, and answer how far it was read. None:
    the file cannot be read.

    A file that is not there yet was read to 0, whatever ``since`` is: Claude
    Code begins a session's after the hooks of its start have run, and what
    they handed over is the first thing in it. ``since`` None, or past the end
    of the file (another file by the same name), means that what is there is
    not news. A line still being written is left for the next time; one that
    is no entry says nothing."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            if since is None or size < since:
                return size
            done = f.seek(max(since, size - AT_MOST))
            for line in f:
                if not line.endswith(b"\n"):
                    break
                done += len(line)
                if any(mark in line for mark in marks) and (entry := parse(line)) is not None:
                    tell(entry)
            return done
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def parse(line: bytes) -> dict[str, Any] | None:
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):  # cut in half, or nested past what the parser follows
        return None
    return entry if isinstance(entry, dict) else None
