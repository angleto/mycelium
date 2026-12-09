"""What a session row shows of the agent's last answer (docs/adr/0079,
amendment of 2026-12-08).

A person reads the row to decide what to write to the session next. The
answers this serves follow one rule: the state in the first line, the
question for the person at the end. So the row shows two pieces of the
answer, chosen without a model:

- the **status**: the first non-empty line;
- the **ask**: the paragraph holding the last question mark that ends a
  sentence, or, when the answer asks nothing, its last paragraph.

Measured on 2026-12-08 against the first draft of this feature, which showed
the first 1500 characters: in three answers of 2415, 2415 and 1705
characters the question began at 2096, 2096 and 1606, so the excerpt cut off
exactly what the person had to answer. The first line and the last
question's paragraph are read from both ends, so the length of the middle
does not matter.

What counts as a question mark: one followed by whitespace, the end of the
text, or closing punctuation. A ``?`` inside a URL (``?page=2``), inside
inline code or inside a fenced code block is not a question, and a fenced
block is never chosen as the ask.

What it does not do: tell a rhetorical question from a real one, or find a
question written without a question mark. Both fall back to the last
paragraph, which in an answer that follows the rule is where the question
is anyway.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The longest status line shown. A first line longer than this is a
#: paragraph, not a status, and the row is one line.
STATUS_CHARS = 300

#: The longest ask shown. Longer, its END is kept: the question closes it.
ASK_CHARS = 1200

_FENCE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_URL = re.compile(r"https?://\S+")
# A question mark that ends a sentence: followed by whitespace, the end, or
# what closes a sentence in Markdown or prose.
_LIST_ITEM = re.compile(r"^\s*(?:\d+[.)]|[-*+])\s")
_QUESTION = re.compile(r"\?(?=$|[\s)\]\"'*_.,:;!\u00bb\u201d\u2019])")


@dataclass(frozen=True, slots=True)
class Excerpt:
    status: str | None
    #: None when it would repeat the status (a one-paragraph answer).
    ask: str | None
    #: Whether ``ask`` is the paragraph of a question, or the last paragraph
    #: of an answer that asks nothing.
    asks: bool


def _blocks(text: str) -> list[tuple[str, bool]]:
    """Paragraphs in order, each with whether it is a fenced code block.
    Blank lines separate paragraphs outside a fence and nowhere inside."""
    blocks: list[tuple[str, bool]] = []
    current: list[str] = []
    in_fence = False

    def flush(code: bool) -> None:
        if current and any(line.strip() for line in current):
            blocks.append(("\n".join(current).strip("\n"), code))
        current.clear()

    for line in text.split("\n"):
        if _FENCE.match(line):
            if in_fence:
                current.append(line)
                flush(code=True)
                in_fence = False
            else:
                flush(code=False)
                current.append(line)
                in_fence = True
            continue
        if in_fence:
            current.append(line)
        elif line.strip():
            current.append(line)
        else:
            flush(code=False)
    flush(code=in_fence)
    return blocks


def _asks(paragraph: str) -> bool:
    prose = _URL.sub(" ", _INLINE_CODE.sub(" ", paragraph))
    return _QUESTION.search(prose) is not None


def _clip_head(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _clip_tail(s: str, n: int) -> str:
    return s if len(s) <= n else "…" + s[-(n - 1) :].lstrip()


def excerpt(reply: str | None) -> Excerpt:
    """The status and the ask of an answer, deterministic and model-free."""
    text = (reply or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return Excerpt(status=None, ask=None, asks=False)
    status = next(line.strip() for line in text.split("\n") if line.strip())
    prose = [b for b, code in _blocks(text) if not code]
    at = next((i for i in range(len(prose) - 1, -1, -1) if _asks(prose[i])), None)
    asks = at is not None
    chosen: str | None
    if at is None:
        chosen = prose[-1] if prose else None
    else:
        # The options of a question written as a list, one blank line below
        # it, belong to it: 17 of 356 measured answers did that, and the row
        # showed a question whose numbered answers were missing.
        tail = prose[at + 1 :]
        options = tail if tail and all(_LIST_ITEM.match(b) for b in tail) else []
        chosen = "\n\n".join([prose[at], *options])
    if chosen is not None and chosen.lstrip().startswith(status):
        # The ask is the first paragraph: what the row already shows as the
        # status is not repeated under it.
        chosen = chosen.lstrip()[len(status) :].strip() or None
    return Excerpt(
        status=_clip_head(status, STATUS_CHARS),
        ask=_clip_tail(chosen, ASK_CHARS) if chosen else None,
        asks=asks,
    )
