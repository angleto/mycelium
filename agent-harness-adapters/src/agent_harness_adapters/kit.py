"""The kit's own command, by which a model asks for methods no file and no
command would have brought (docs/adr/0134, decision 2, ``asked``).

It is found among the settled calls, by its text: no hook fires for it, and the
command itself cannot know which reader ran it. What it prints is its own
affair; here it is only recognised."""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterable, Iterator, Sequence
from itertools import pairwise
from typing import NamedTuple

#: The command. Its options name the parts of the work: each takes names
#: separated by commas, and may be given more than once.
COMMAND = ("mycelium", "methods", "ask")

#: What ends a command and begins another, a line's end included.
_BETWEEN = "();<>|&\n"


class Named(NamedTuple):
    """What was asked for, by the option of the same name."""

    registers: tuple[str, ...] = ()
    facets: tuple[str, ...] = ()
    stacks: tuple[str, ...] = ()


def asked(commands: Iterable[str]) -> Named | None:
    """What shell commands ask for, or None when none of them runs the kit's
    command. A text the shell itself would not read asks for nothing."""
    ours = [words for text in commands for words in _of_the_kit(text)]
    if not ours:
        return None
    return Named(*(_values(ours, f"--{option}") for option in Named._fields))


def _of_the_kit(text: str) -> list[list[str]]:
    if COMMAND[1] not in text or COMMAND[2] not in text:
        return []
    try:
        return [words for words in _commands(text) if _is_ours(words)]
    except ValueError:  # a quote left open
        return []


def _commands(text: str) -> Iterator[list[str]]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_BETWEEN)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""  # it would take the end of the line with the comment
    words: list[str] = []
    for word in lexer:
        if word and all(c in _BETWEEN for c in word):
            yield words
            words = []
        else:
            words.append(word)
    yield words


def _is_ours(words: Sequence[str]) -> bool:
    rest = list(words)
    while rest and "=" in rest[0] and rest[0].split("=", 1)[0].isidentifier():
        rest.pop(0)  # a variable set for this command alone
    if len(rest) < len(COMMAND):
        return False
    return (os.path.basename(rest[0]), rest[1], rest[2]) == COMMAND


def _values(ours: Iterable[Sequence[str]], option: str) -> tuple[str, ...]:
    given: list[str] = []
    for words in ours:
        given += [w.split("=", 1)[1] for w in words if w.startswith(option + "=")]
        given += [after for word, after in pairwise(words) if word == option]
    names = (name.strip() for value in given for name in value.split(","))
    return tuple(dict.fromkeys(name for name in names if name))
