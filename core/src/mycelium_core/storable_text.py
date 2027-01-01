"""Which strings PostgreSQL can hold, asked at the doors of the system.

Python, JSON and pydantic take two strings that no text or jsonb column takes:
one with the character zero, and one with half of a surrogate pair, which
nothing can encode either. Left to the database, both are an error of the
server: on d87ee7608 31 routes of the API and 22 MCP tools answered "internal
error" to a zero (task e4d25d5d).

Asked of a JSON body, of a body streamed as text and of a tool's arguments. What
this does not cover: text that reaches a query from a query string or a form.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from enum import StrEnum
from typing import Any


class TextFault(StrEnum):
    """Why a string cannot be stored, in the words a refusal gives."""

    nul = "a string holds the character zero (U+0000)"
    surrogate = "a string holds half of a surrogate pair"


def _strings(value: object) -> Iterator[str]:
    """Every string of a JSON value, keys included, and of the tuples and sets
    Python may hold in its place. By a stack and not by recursion: a body may be
    as deep as the parser lets it. A value that holds itself would never end; no
    JSON does."""
    left = [value]
    while left:
        found = left.pop()
        if isinstance(found, str):
            yield found
        elif isinstance(found, Mapping):
            left.extend(found.keys())
            left.extend(found.values())
        elif isinstance(found, list | tuple | set | frozenset):
            left.extend(found)


def text_fault(value: object) -> TextFault | None:
    """What keeps a string of the JSON value ``value`` out of the database, or
    None. Half a pair is said before a zero, wherever the two are: nothing can
    even write it back, so a caller that can answer a zero in better words may
    let that one through and not this one."""
    nul = None
    for text in _strings(value):
        try:
            text.encode()
        except UnicodeEncodeError:
            return TextFault.surrogate
        if "\x00" in text:
            nul = TextFault.nul
    return nul


#: What such a string can come from: the escape of a zero or of a surrogate; the
#: three bytes of a surrogate, which the parser accepts though they are not
#: UTF-8; or anything at all in the encodings of two and four bytes a character,
#: which the parser reads too and which alone hold a zero byte (it refuses a zero
#: written as itself). A pair written whole matches as well, and so does a
#: backslash followed by ``u0000``, so a match is only the reason to look.
MAY_HOLD_A_FAULT = re.compile(rb"\\u(?:0000|[dD][89a-fA-F])|\xed[\xa0-\xbf]|\x00")


def read_json(raw: bytes) -> tuple[Any, TextFault | None]:
    """``raw`` parsed, and what is wrong with a string in it. A ``ValueError``
    if the parser does not take it: not text, not the grammar, a number with more
    digits than it reads, or nested deeper than it goes, which it says with a
    ``RecursionError`` no caller expects."""
    try:
        parsed = json.loads(raw)
    except RecursionError as exc:
        raise ValueError("nested too deep") from exc
    return parsed, text_fault(parsed) if MAY_HOLD_A_FAULT.search(raw) else None


__all__ = ["MAY_HOLD_A_FAULT", "TextFault", "read_json", "text_fault"]
