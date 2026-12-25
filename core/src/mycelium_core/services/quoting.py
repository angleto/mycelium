"""The frame around text somebody else wrote, where it enters what an agent
reads.

A margin of provenance: it says whose text it is and from when, and keeps
that text from passing for a heading, for an instruction of the hub's or for
the end of the frame. Every line of it starts with a fixed prefix, and the
frame's own markers are taken out of it first, repeatedly, so that removing
one does not leave another behind. Short fields (a title, a label, a name)
come from others as well: :func:`short` puts one on a single line, cleaned
and between quotes.

What it does not do: it is no defence from injection. A model can follow an
instruction it reads inside the frame, and a marker written with look-alike
or invisible characters is not recognised, only prefixed. What protects is
that no agent's text becomes another session's prompt (docs/adr/0079).
"""

from __future__ import annotations

import json
import re

_OPEN = "<<<QUOTED"
CLOSE = "<<<END QUOTED>>>"
PREFIX = "| "
#: A short field longer than this is cut, and says so with an ellipsis.
SHORT_MAX_CHARS = 300

# Either marker up to its closing brackets when it has them, whatever its
# case, spacing and number of brackets.
_MARKER = re.compile(r"<{2,}\s*(?:END\s*)?QUOTED\b(?:[^<>\n]*>{2,})?", re.IGNORECASE)


def clean(text: str) -> str:
    """``text`` with no marker of the frame in it."""
    while True:
        cleaned = _MARKER.sub("", text)
        if cleaned == text:
            return cleaned
        text = cleaned


def short(text: str, *, max_chars: int = SHORT_MAX_CHARS) -> str:
    """A short field somebody else wrote, on one line and between quotes."""
    line = clean(" ".join(text.split()))
    if len(line) > max_chars:
        line = line[: max_chars - 1] + "…"
    return json.dumps(line, ensure_ascii=False)


def frame(text: str, *, what: str, author: str | None, when: str | None) -> str:
    """``text`` framed. ``what`` is the hub's own word for what it is (a
    comment, a description) and is not framed; ``author`` is."""
    head = [what]
    if author:
        head.append(short(author))
    if when:
        head.append(when)
    # ``splitlines`` and not a split on "\n": a carriage return or a Unicode
    # line separator starts a line too, and it would start without a prefix.
    lines = clean(text).strip().splitlines()
    return "\n".join([f"{_OPEN} {', '.join(head)}>>>", *(PREFIX + x for x in lines), CLOSE])


def gives(text: str, what: str) -> bool:
    """Whether ``text`` has a frame of ``what``. Nothing quoted can pretend to
    be one: a line inside a frame starts with its prefix."""
    lines = text.splitlines()
    return any(x.startswith((f"{_OPEN} {what},", f"{_OPEN} {what}>>>")) for x in lines)


__all__ = ["CLOSE", "PREFIX", "clean", "frame", "gives", "short"]
