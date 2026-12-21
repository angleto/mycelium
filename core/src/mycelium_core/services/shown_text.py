"""Text an agent or a person wrote, placed inside a sentence the server
writes for a person to decide from (task 5f5e8241).

A title is data, and in the sentence of a proposed act it stood as part of
the sentence: a title holding U+202E showed the rest of the row mirrored,
the act and the session included, and one reading ``harmless: Set a task's
budget? Asked by assistant @boss`` read as another act and another asker
(verification of a23fe3ce, 2026-12-21). :func:`quoted` marks where such a
text begins and ends, with a mark the text cannot contain; :func:`clean`
removes what would act on the text around it.

What it does not cover: letters of one script that look like another's, and
marks stacked on a letter, stay as written. Two texts that look alike are
told apart by the short id the sentence gives beside each. A text that is
nothing but the words of another sentence still says them, between its
marks. Zero-width joiners go with the other format characters, so a joined
emoji is said as its parts: the title itself is stored as written.
"""

from __future__ import annotations

import unicodedata

OPEN, CLOSE = "\u201c", "\u201d"

# FIRST STRONG ISOLATE and POP DIRECTIONAL ISOLATE: a right-to-left title
# keeps its own order and does not reorder the id and the words after it.
_ISOLATE, _END_ISOLATE = "\u2068", "\u2069"

#: Quotation marks Unicode does not file as Pi or Pf (initial, final).
_MORE_QUOTES = frozenset(
    '"\u02ba\u02ee\u201a\u201e\u2033\u2036\u275d\u275e\u276e\u276f\u301d\u301e\u301f\uff02'
)


def _char(c: str) -> str:
    category = unicodedata.category(c)
    if category in {"Cc", "Zl", "Zp"}:
        return " "
    # Format characters (every bidi control, zero-width ones), and code
    # points with no agreed appearance.
    if category in {"Cf", "Co", "Cs", "Cn"}:
        return ""
    if category in {"Pi", "Pf"} or c in _MORE_QUOTES:
        return "'"
    return c


def clean(value: str) -> str:
    """``value`` on one line, with no character that acts on the text around
    it and no double quotation mark."""
    return " ".join("".join(_char(c) for c in value).split())


def quoted(value: str, limit: int | None = None) -> str:
    """``value`` cleaned, cut to ``limit`` characters where the place it goes
    to holds only so many, between the marks that say where it begins and
    ends."""
    text = clean(value)
    if limit is not None and len(text) > limit:
        text = text[:limit].rstrip() + "\u2026"
    if any(unicodedata.bidirectional(c) in {"R", "AL", "AN"} for c in text):
        text = f"{_ISOLATE}{text}{_END_ISOLATE}"
    return f"{OPEN}{text}{CLOSE}"


#: What of a title a notification's own title carries: that column holds 300
#: characters and a task's title may be 300 alone, so the sentence around it
#: made the message of a decision fail to be written.
IN_TITLE = 200

__all__ = ["CLOSE", "IN_TITLE", "OPEN", "clean", "quoted"]
