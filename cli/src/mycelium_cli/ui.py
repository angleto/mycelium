"""Rendering helpers (Rich + JSON) shared by all commands.

The ``--json`` global flag flips every formatter into machine-readable
mode, so a script can do ``mycelium task list --json | jq '.[].id'`` without
the CLI ever fighting it.
"""

from __future__ import annotations

import datetime as dt
import json as _json
import os
import re
import sys
import tempfile
from collections.abc import Iterable, Sequence
from subprocess import run
from typing import Any

from rich.console import Console
from rich.table import Table
from rich.text import Text

_console: Console | None = None
_err_console: Console | None = None
_json_mode = False


def set_json_mode(on: bool) -> None:
    global _json_mode
    _json_mode = on


def json_mode() -> bool:
    return _json_mode


def out() -> Console:
    global _console
    if _console is None:
        _console = Console(highlight=False, soft_wrap=False)
    return _console


def err() -> Console:
    global _err_console
    if _err_console is None:
        _err_console = Console(stderr=True, highlight=False, soft_wrap=False)
    return _err_console


def emit_json(payload: Any) -> None:
    _console_or_plain_print(_json.dumps(payload, indent=2, default=_json_default))


def emit_table(
    title: str | None,
    columns: Sequence[str],
    rows: Iterable[Sequence[Any]],
) -> None:
    if _json_mode:
        emit_json([dict(zip(columns, r, strict=False)) for r in rows])
        return
    table = Table(title=title, show_lines=False)
    for col in columns:
        table.add_column(col, overflow="fold")
    for r in rows:
        table.add_row(*[_fmt_cell(v) for v in r])
    out().print(table)


#: What a terminal obeys: every control character but a new line and a tab.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def plain(words: object, style: str = "") -> Text:
    """Words this CLI did not write, shown as they are: a server's, a file's
    name, a session's. A string given to a console is read as markup, so
    ``[/x]`` in it ends the command in an error, and ``[x]`` is not shown."""
    return Text(_CONTROL.sub("\N{REPLACEMENT CHARACTER}", str(words)), style=style)


def info(msg: str | Text) -> None:
    """A string is markup: what holds :func:`plain` words is a ``Text``."""
    if _json_mode:
        return
    out().print(msg)


def success(msg: str | Text) -> None:
    """As :func:`info`."""
    if _json_mode:
        return
    out().print(msg, style="green")


def warn(msg: str) -> None:
    """``msg`` is words, not markup: it often quotes the server's."""
    if _json_mode:
        err().print(plain(msg, "yellow"))
    else:
        err().print(Text.assemble(("warning: ", "yellow"), plain(msg)))


def fail(msg: str, *, hint: str | None = None) -> None:
    """``msg`` and ``hint`` are words, not markup: every command ends here
    with what the server answered."""
    if _json_mode:
        # On one line whatever the width: a new line inside a string is not JSON.
        err().print(plain(_json.dumps({"error": msg, "hint": hint})), soft_wrap=True)
    else:
        err().print(Text.assemble(("error: ", "red"), plain(msg)))
        if hint:
            err().print(Text.assemble(("hint: ", "dim"), plain(hint)))


def body_or_none(raw: str | None) -> str | None:
    """A markdown body read from stdin, ``$EDITOR`` or a file: the bytes
    verbatim when it has content, ``None`` when it is blank.

    The call sites used to write ``raw.strip() or None``, which answers two
    different questions with one expression. "Did the user write anything?"
    is a question about the STRIPPED text; "what do we send?" is not.
    Stripping what gets sent demoted a body opening with a 4-space indented
    code block to a paragraph and ate a trailing two-space hard break -- and
    since only some subcommands did it (``note create`` stripped,
    ``note edit`` did not), the same text meant different bytes depending on
    how it arrived. docs/markdown-syntax.md promises the CLI writes the bytes
    it was given.
    """
    if raw is None:
        return None
    return raw if raw.strip() else None


def edit_in_editor(initial: str = "", *, suffix: str = ".md") -> str | None:
    """Open ``$EDITOR`` on a tempfile preloaded with ``initial`` and
    return the saved buffer, or ``None`` when the editor FAILED.

    The two used to be the same answer: a failed editor returned ``""``,
    which is also what a user who empties the buffer and saves returns.
    Nothing could tell them apart, and the three callers that edit
    EXISTING text -- a note body, a task description, a note part --
    wrote that empty string straight back, so a crashed editor silently
    blanked the thing being edited (and, for a note, re-derived its
    title from nothing). The docstring claimed an abort convention that
    no caller had ever implemented.

    ``None`` means "do not write". ``""`` still means "the user really
    did empty it", which stays a legal edit through the explicit route.
    """
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nvim"
    with tempfile.NamedTemporaryFile("w+", suffix=suffix, delete=False) as fh:
        path = fh.name
        fh.write(initial)
    try:
        proc = run([editor, path], check=False)  # noqa: S603
        if proc.returncode != 0:
            return None
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _fmt_cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, dt.datetime):
        return v.astimezone().strftime("%Y-%m-%d %H:%M")
    if isinstance(v, dt.date):
        return v.isoformat()
    return str(v)


def _json_default(v: Any) -> Any:
    if isinstance(v, dt.datetime | dt.date):
        return v.isoformat()
    raise TypeError(f"not JSON-serialisable: {type(v).__name__}")


def _console_or_plain_print(s: str) -> None:
    # When stdout is piped to ``jq``/``less`` we want raw output, not the
    # Rich Console (which can add control chars even in dumb mode).
    if sys.stdout.isatty() and not _json_mode:
        out().print(s)
    else:
        sys.stdout.write(s + "\n")
