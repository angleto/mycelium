"""The one reader of the hook entries in a host's settings: whether an entry
is ours, and what it runs.

What this CLI writes has one form: ``mycelium-hook``, by its path quoted for a shell, then
options. A settings file is the person's, though, and a command in it may
name ``mycelium-hook`` in many ways: a wrapper, a pipe, an argument of
another program. So two questions are asked here, and nowhere else.
:func:`names` says whether an entry names us at all, in whatever form.
:func:`read` says what it runs, reading the command once, as a shell reads
it, into a :class:`HookCommand`; changing one writes a whole new command.

What does not read as our form is None, and None is no answer: whoever asks
says that it could not tell, and never takes the entry for one that does not
start a relay, or runs one mode and not the other. The text is not searched
for either: that spoiled the path that held a space, took a person's
``tee -a .../mycelium-hook`` for ours, and missed the ``--boundary`` that
touches a quote (task 50d70773).
"""

from __future__ import annotations

import enum
import os
import re
import shlex
from collections.abc import Sequence
from typing import Any, NamedTuple

#: The executable every hook of ours runs, and the word by which an entry is
#: first noticed.
MARK = "mycelium-hook"


class Mode(enum.StrEnum):
    """What a hook of ours does, by the option that asks for it. One event
    may have an entry for each: the second is no duplicate of the first."""

    #: Report what the event says of the session.
    ATTENTION = ""
    #: The boundary rule at the end of a turn (docs/adr/0119).
    BOUNDARY = "--boundary"
    #: Hand over what this machine's deliverer has for the moment, then report
    #: as :attr:`ATTENTION` does (docs/adr/0134). With a number, at a start:
    #: one more process that hands over, and does nothing else.
    DELIVER = "--deliver"


#: On ``SessionStart``, where the session is opened: start the relay too.
RELAY_FLAG = "--with-relay"
#: The host's event, before the rest, for a host whose payload may not name it.
EVENT_OPTION = "--event"
_COPY = re.compile(r"[1-9][0-9]?", re.ASCII)


class Asked(NamedTuple):
    """What the options beside the host ask ``mycelium-hook`` for."""

    mode: Mode = Mode.ATTENTION
    #: Which of the processes of a start that only hand over, from 1; None for
    #: the one that opens the session, and at every other event.
    copy: int | None = None
    relay: bool = False
    event: str | None = None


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


class HookCommand(NamedTuple):
    """``mycelium-hook`` run by its path or its name, with options that ask
    for one thing it does (:func:`_asks_for_one_thing`)."""

    executable: str
    options: tuple[str, ...] = ()
    #: Where a shell finds the executable; None when it does not.
    found: str | None = None

    @property
    def asked(self) -> Asked:
        return asked(split_host(self.options)[1])

    @property
    def mode(self) -> Mode:
        return self.asked.mode

    @property
    def relay(self) -> bool:
        return self.asked.relay

    @property
    def opens(self) -> bool:
        """At a start, it is the one that opens the session."""
        asked = self.asked
        return asked.mode is not Mode.BOUNDARY and asked.copy is None

    def spelled(self) -> str:
        return shlex.join((self.executable, *self.options))


def split_host(args: Sequence[str]) -> tuple[str | None, list[str]]:
    """The host ``--host <h>`` or ``--host=<h>`` names, None when nothing
    does, and the other options: how ``mycelium-hook`` reads its own."""
    host: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--host":
            if i + 1 >= len(args):
                raise ValueError("--host requires a host name")
            host = args[i + 1].strip()
            i += 1
        elif arg.startswith("--host="):
            host = arg.split("=", 1)[1].strip()
        else:
            rest.append(arg)
        i += 1
    return host, rest


def asked(options: Sequence[str]) -> Asked:
    """What the options left by :func:`split_host` ask for, in the one order
    they are written in. ``ValueError`` for any others: ``mycelium-hook`` does
    not do what they say."""
    rest, event = list(options), None
    if len(rest) > 1 and rest[0] == EVENT_OPTION:
        event, rest = rest[1], rest[2:]
    if relay := rest[-1:] == [RELAY_FLAG]:
        rest.pop()
    if not rest:
        return Asked(relay=relay, event=event)
    if rest == [Mode.BOUNDARY] and not relay:
        return Asked(Mode.BOUNDARY, event=event)
    if rest == [Mode.DELIVER]:
        return Asked(Mode.DELIVER, relay=relay, event=event)
    if len(rest) == 2 and rest[0] == Mode.DELIVER and _COPY.fullmatch(rest[1]) and not relay:
        return Asked(Mode.DELIVER, copy=int(rest[1]), event=event)
    raise ValueError(f"not options of {MARK}: {' '.join(options)}")


def _asks_for_one_thing(options: Sequence[str]) -> bool:
    """Whether ``mycelium-hook`` does with the options what they say."""
    try:
        asked(split_host(options)[1])
    except ValueError:
        return False
    return True


def names(entry: dict[str, Any]) -> bool:
    """Whether a hook entry names ``mycelium-hook``: in its command, or in
    the arguments a host runs it with when it uses no shell."""
    return MARK in str(entry.get("command", "")) or MARK in str(entry.get("args", ""))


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
        if named and (options := _options(rest)) is not None:
            # Deferred import: for whoever reads settings, which no hook does.
            import shutil

            return HookCommand(word, options, shutil.which(word))
    rest = text.removeprefix(executable)
    if rest != text and (options := _options(rest)) is not None:
        return HookCommand(executable, options)
    return None


def _options(text: str) -> tuple[str, ...] | None:
    if not _OPTIONS.fullmatch(text):
        return None
    options = tuple(text.split())
    return options if _asks_for_one_thing(options) else None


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
