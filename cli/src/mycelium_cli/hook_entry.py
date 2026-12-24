"""The command of a hook entry this CLI writes into a host's settings: how it
is spelled, and how it is recognised again.

It has one form: ``mycelium-hook``, by its path quoted for a shell, then
options. A settings file is the person's, though, and a command in it may
name ``mycelium-hook`` in many ways: a wrapper, a pipe, an argument of
another program. So a command is read once, as a shell reads it, into a
:class:`HookCommand`, and changing it writes a whole new one. What does not
read as that form is None: nothing here rewrites it, and whoever asks says
that it could not tell. Nothing looks for our name in the text and replaces
what it finds there, which spoiled the path that held a space and took a
person's ``tee -a .../mycelium-hook`` for ours (task 50d70773).
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from dataclasses import dataclass
from typing import Any

#: The executable every hook of ours runs, and the word by which an entry is
#: first noticed.
MARK = "mycelium-hook"

_VARIABLE = r"\$(?:[A-Za-z_]\w*|\{[A-Za-z_]\w*\})"
#: One piece of a shell word. What matches none of them (a substitution, an
#: operator, a pattern) makes a command that is not of our form.
_PIECE = re.compile(
    r"'(?P<single>[^']*)'"
    rf'|"(?P<double>(?:[^"\\$`]|\\[^\n]|{_VARIABLE})*)"'
    r"|\\(?P<escaped>[^\n])"
    rf"|(?P<variable>{_VARIABLE})"
    r"|(?P<plain>(?:[^\s'\"\\$`;&|<>()*?\[\]{}~#!]|(?<=\S)[~#!])+)",
    re.ASCII,
)
_IN_DOUBLE_QUOTES = re.compile(rf'\\(?P<escaped>[$`"\\])|(?P<variable>{_VARIABLE})', re.ASCII)
#: What a shell splits or expands again in the value of an unquoted variable.
_NOT_ONE_WORD = re.compile(r"[\s*?\[]")
#: Options need no quoting, in what we write and in what we read.
_OPTIONS = re.compile(r"(?:[ \t]+[\w@%+=:,./-]+)*", re.ASCII)


@dataclass(frozen=True, slots=True)
class HookCommand:
    """``mycelium-hook`` run by its path or its name, with options."""

    executable: str
    options: tuple[str, ...] = ()
    #: Where a shell finds the executable; None when it does not.
    found: str | None = None

    def spelled(self) -> str:
        return shlex.join((self.executable, *self.options))


def read(entry: dict[str, Any], executable: str) -> HookCommand | None:
    """The command of a hook entry when it is of our form, else None.

    ``executable`` is this CLI's own ``mycelium-hook``. Earlier releases
    wrote it without quotes, and no shell finds a path with a space written
    so: that spelling is recognised by comparing it whole."""
    command = entry.get("command")
    # With ``args`` a host runs the command without a shell.
    if not isinstance(command, str) or "args" in entry:
        return None
    text = command.strip(" \t\n")
    first = _first_word(text)
    if first is not None:
        word, rest = first
        # A path relative to a directory is another file in every session (and
        # one that begins with NAME= is no command at all).
        named = word == MARK or (os.path.isabs(word) and os.path.basename(word) == MARK)
        if named and _OPTIONS.fullmatch(rest):
            return HookCommand(word, tuple(rest.split()), shutil.which(word))
    rest = text.removeprefix(executable)
    if rest != text and _OPTIONS.fullmatch(rest):
        return HookCommand(executable, tuple(rest.split()))
    return None


def _first_word(text: str) -> tuple[str, str] | None:
    """The first word of a command as a shell reads it, and the text after
    it; None when that takes more than quotes and variables, or a variable
    whose value is not known here (a host sets some for its hooks alone)."""
    word, at = (os.path.expanduser("~"), 1) if text.startswith("~/") else ("", 0)
    while at < len(text) and text[at] not in " \t":
        piece = _PIECE.match(text, at)
        if piece is None:
            return None
        value, at = piece[piece.lastindex or 0], piece.end()
        try:
            if piece.lastgroup == "double":
                value = _IN_DOUBLE_QUOTES.sub(_in_double_quotes, value)
            elif piece.lastgroup == "variable":
                value = _value(value)
                if _NOT_ONE_WORD.search(value):
                    return None
        except KeyError:
            return None
        word += value
    return word, text[at:]


def _in_double_quotes(m: re.Match[str]) -> str:
    return m["escaped"] or _value(m["variable"])


def _value(variable: str) -> str:
    return os.environ[variable.strip("${}")]
