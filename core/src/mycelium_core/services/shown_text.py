"""Text an agent or a person wrote, placed inside a sentence the server
writes for a person to decide from (task 5f5e8241).

A title is data, and in the sentence of a proposed act it stood as part of
the sentence: a title holding U+202E showed the rest of the row mirrored,
the act and the session included, and one reading ``harmless: Set a task's
budget? Asked by assistant @boss`` read as another act and another asker
(verification of a23fe3ce, 2026-12-21).

A sentence is therefore a list of :class:`Said`: the server's words, and the
texts somebody else wrote, each apart. A page draws each text of theirs in
an element of its own; :func:`plain` writes the same sentence where only
characters exist (a notification, a terminal), each text between quotation
marks it cannot contain and, when it holds anything but left-to-right
letters, between isolates. The page drew the sentence as one string before,
in an element whose direction came from its first letter: a Hebrew title of
a predecessor put the successor first, and the arrow read backwards
(verification of 05cd6c8d, 2026-12-21).

What cleaning removes, and only that: control characters, the bidi
overrides and embeddings, an isolate left open or closed twice, characters
that take no space and shape nothing (zero-width space, soft hyphen, tag
characters outside a flag). A joiner stays between two characters it can
join, so Persian words and joined emoji are said as written, and so does a
character newer than this Python's Unicode table. What it changes: a double
quotation mark in a quoted text becomes a single one.

What it does not cover: letters of one script that look like another's, and
marks stacked on a letter, stay as written. Two texts that look alike are
told apart by the short id the sentence gives beside each. A text that is
nothing but the words of another sentence still says them, between its
marks.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from mycelium_core.i18n import MessageCode, render

OPEN, CLOSE = "\u201c", "\u201d"

# FIRST STRONG ISOLATE and POP DIRECTIONAL ISOLATE: a right-to-left title
# keeps its own order and does not reorder the id and the words after it.
_ISOLATE, _END_ISOLATE = "\u2068", "\u2069"

#: Quotation marks Unicode does not file as Pi or Pf (initial, final).
_MORE_QUOTES = frozenset(
    '"\u02ba\u02ee\u201a\u201e\u2033\u2036\u275d\u275e\u276e\u276f\u301d\u301e\u301f\uff02'
)

#: The bidi classes that cannot reorder a left-to-right sentence: its own
#: letters, numbers, marks, spaces and neutrals. Any other, one this Python
#: does not know included, gets the text isolated.
_KEEPS_ORDER = frozenset({"L", "EN", "ES", "ET", "CS", "NSM", "BN", "B", "S", "WS", "ON"})

_OPENS, _JOINERS = frozenset("\u2066\u2067\u2068"), frozenset("\u200c\u200d")

#: Takes no space, shapes nothing: soft hyphen, Mongolian vowel separator,
#: zero-width space, word joiner and invisible operators, deprecated format
#: characters, byte order mark, interlinear annotation, the default-ignorable
#: plane of tags.
_UNSEEN = re.compile(
    "[\u00ad\u180e\u200b\u2060-\u2065\u206a-\u206f\ufeff\ufff9-\ufffb\U000e0000-\U000e0fff]"
)
#: A flag of a region is a black flag and tag characters: the one place
#: they are seen.
_FLAG = re.compile("(\U0001f3f4[\U000e0020-\U000e007e]+\U000e007f)")


def _balanced(line: str) -> str:
    """``line`` without the isolates that have no partner in it."""
    opened: list[int] = []
    kept: set[int] = set()
    for i, c in enumerate(line):
        if c in _OPENS:
            opened.append(i)
        elif c == _END_ISOLATE and opened:
            kept |= {opened.pop(), i}
    both = _OPENS | {_END_ISOLATE}
    return "".join(c for i, c in enumerate(line) if c not in both or i in kept)


def _joined(line: str) -> str:
    """``line`` with a joiner only between two characters it can join."""

    def joins(c: str) -> bool:
        return unicodedata.category(c)[0] in "LMS" or unicodedata.category(c) == "Cn"

    out: list[str] = []
    for i, c in enumerate(line):
        if c in _JOINERS:
            after = line[i + 1] if i + 1 < len(line) else " "
            if not out or not joins(out[-1]) or not joins(after):
                continue
        out.append(c)
    return "".join(out)


def _seen(line: str) -> str:
    kept = [part if i % 2 else _UNSEEN.sub("", part) for i, part in enumerate(_FLAG.split(line))]
    out = []
    for c in "".join(kept):
        category = unicodedata.category(c)
        if category in {"Cc", "Zl", "Zp"}:
            out.append(" ")
        elif "\u202a" <= c <= "\u202e" or category == "Cs" or ord(c) & 0xFFFE == 0xFFFE:
            continue
        else:
            out.append(c)
    return _joined(_balanced("".join(out)))


def neutral(value: str) -> str:
    """``value`` with its own lines and marks, and no character that acts on
    the text around it: for a text shown by itself (a reason, the context of
    a question)."""
    lines = (_seen(line).rstrip() for line in re.split(r"\r\n|[\n\r\u2028\u2029]", value))
    return "\n".join(lines).strip()


def clean(value: str) -> str:
    """``value`` on one line, neutral, with no double quotation mark: a text
    to stand in a sentence."""
    text = "".join(
        "'" if unicodedata.category(c) in {"Pi", "Pf"} or c in _MORE_QUOTES else c
        for c in _seen(value)
    )
    return _joined(" ".join(text.split()))


def isolated(value: str) -> str:
    """``value`` in plain text, between isolates when it could reorder what
    is around it."""
    if all(unicodedata.bidirectional(c) in _KEEPS_ORDER for c in value):
        return value
    return f"{_ISOLATE}{value}{_END_ISOLATE}"


@dataclass(frozen=True, slots=True)
class Said:
    """A piece of a sentence. ``theirs``: somebody else wrote it, and it is
    drawn apart from the words around it."""

    text: str
    theirs: bool = False


def quote(value: str, limit: int | None = None) -> list[Said]:
    """``value`` cleaned, cut to ``limit`` characters where the place it goes
    to holds only so many, between the marks that say where it begins and
    ends."""
    text = clean(value)
    if limit is not None and len(text) > limit:
        text = clean(text[:limit]) + "\u2026"
    return [Said(OPEN), Said(text, theirs=True), Said(CLOSE)]


def joined(pieces: Iterable[Said]) -> list[Said]:
    """The same sentence with the server's adjacent words in one piece."""
    out: list[Said] = []
    for p in pieces:
        if out and not p.theirs and not out[-1].theirs:
            out[-1] = Said(out[-1].text + p.text)
        elif p.text:
            out.append(p)
    return out


def separated(items: Iterable[list[Said]], between: str) -> list[Said]:
    out: list[Said] = []
    for item in items:
        if out:
            out.append(Said(between))
        out.extend(item)
    return joined(out)


def compose(code: MessageCode, lang: str, /, **values: str | int | list[Said]) -> list[Said]:
    """The catalogue's sentence with a list of pieces in place of a
    parameter. Only markers go through the template, never a text."""
    marks = {name: f"\ue000{i}\ue001" for i, name in enumerate(values)}
    given = list(values.values())
    out: list[Said] = []
    for i, piece in enumerate(re.split("\ue000([0-9]+)\ue001", render(code, lang, **marks))):
        if i % 2 == 0:
            out.append(Said(piece))
        else:
            value = given[int(piece)]
            out.extend(value if isinstance(value, list) else [Said(str(value))])
    return joined(out)


def plain(pieces: Iterable[Said]) -> str:
    """The sentence as characters."""
    return "".join(isolated(p.text) if p.theirs else p.text for p in pieces)


def quoted(value: str, limit: int | None = None) -> str:
    return plain(quote(value, limit))


#: What of a title a notification's own title carries: that column holds 300
#: characters and a task's title may be 300 alone, so the sentence around it
#: made the message of a decision fail to be written.
IN_TITLE = 200

__all__ = [
    "CLOSE",
    "IN_TITLE",
    "OPEN",
    "Said",
    "clean",
    "compose",
    "isolated",
    "joined",
    "neutral",
    "plain",
    "quote",
    "quoted",
    "separated",
]
