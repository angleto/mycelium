"""The kit's own command, by which a model asks for methods no file and no
command would have brought (docs/adr/0134, decision 2, ``asked``).

It is found among the settled calls, by its text: no hook fires for it, and the
command itself cannot know which reader ran it. What it prints is its own
affair; here it is only recognised."""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import replace
from itertools import pairwise
from typing import Any

from agent_harness_adapters.delivery import Event, EventKind

#: The command, and the options that name the parts of the work. Each takes
#: names separated by commas, and may be given more than once.
COMMAND = ("mycelium", "methods", "ask")
FACETS, STACKS = "--facets", "--stacks"

#: What ends a command and begins another, a line's end included.
_BETWEEN = "();<>|&\n"


def with_asked(settled: Event, commands: Iterable[Any]) -> tuple[Event, ...]:
    """The calls that settled and, when one of them ran the kit's command,
    what it asked for: two events of one reader at one moment."""
    facets: list[str] = []
    stacks: list[str] = []
    found = False
    for command in commands:
        if (parts := asked(command)) is not None:
            found = True
            facets += parts[0]
            stacks += parts[1]
    if not found:
        return (settled,)
    ask = replace(
        settled,
        kind=EventKind.ASKED,
        calls=(),
        facets=tuple(dict.fromkeys(facets)),
        stacks=tuple(dict.fromkeys(stacks)),
    )
    return settled, ask


def asked(command: Any) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """The facets and the stacks a shell command asks for, or None when it
    does not run the kit's command. A text the shell itself would not read
    asks for nothing."""
    if not isinstance(command, str) or COMMAND[1] not in command or COMMAND[2] not in command:
        return None
    facets: list[str] = []
    stacks: list[str] = []
    found = False
    try:
        for words in _commands(command):
            if _is_ours(words):
                found = True
                facets += _named(words, FACETS)
                stacks += _named(words, STACKS)
    except ValueError:  # a quote left open
        return None
    if not found:
        return None
    return tuple(dict.fromkeys(facets)), tuple(dict.fromkeys(stacks))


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


def _named(words: Sequence[str], option: str) -> list[str]:
    values = [w.split("=", 1)[1] for w in words if w.startswith(option + "=")]
    values += [after for word, after in pairwise(words) if word == option]
    return [name.strip() for value in values for name in value.split(",") if name.strip()]
