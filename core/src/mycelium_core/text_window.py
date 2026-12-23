"""A window on a long text, for a reader that cannot take it whole.

An MCP client refuses a tool result past a size of its own, and a note part
may be up to ``note_body_max_bytes`` (1 MiB). A cap with no way past it
would be data loss, and a way past it that hands out a download link puts a
credential in the conversation. So a long text is read by windows, each one
within a byte budget, each one saying where the next starts.

Three properties are the contract, and they are why this is one module
rather than a slice at every call site:

- **Bytes on the wire, not characters.** The limit the client applies is on
  what the wire carries, and the wire carries JSON: the gateway serializes
  an answer with ``json.dumps(..., ensure_ascii=False)``, so a character
  costs its UTF-8 bytes except a quote, a backslash and the five control
  characters JSON names (two bytes each) and every other control character
  (six, ``\\u0001``). A window is the longest piece whose JSON encoding,
  without the quotes around it, fits the budget (:func:`wire_bytes`). A
  budget in characters is four times larger on text that is all four-byte
  characters, and a budget in UTF-8 bytes six times larger on text that is
  all control characters: 120,000 bytes of U+0001 were measured at 720,018
  on the wire when the budget counted UTF-8.
- **A window ends at the end of a line** when the window holds one, and
  outside a markdown code block when it can, so a reader never gets half a
  line of markdown. A single line longer than the budget is cut on a
  character boundary, never inside a UTF-8 sequence, and a window holds at
  least one character whatever the budget. Joining the windows in order
  gives back the text exactly.
- **A cursor is bound to the text it was cut from.** It carries the offset
  and a prefix of the text's SHA-256; asked of a text that has changed
  since, it is refused as a stale read with the current version, so two
  revisions are never spliced into one reading.

The same budget bounds a list: :func:`page` ends a page of rows before the
first that would take it past the budget, each row weighed as the answer
writes it (:func:`wire_size`), so a list read pages by what its rows cost
rather than by how many there are, and every list read that does so calls
it rather than weighing rows itself. The budget is the reader's: MCP has
one, REST, which the web reads whole, has none (``OpCtx.page_bytes``).

What it does not do. It cuts on characters, not on grapheme clusters, so a
combining sequence that straddles the budget lands on two windows; joining
them restores it. It measures the text, not the answer around it: the key a
text travels under, its markers and the rest of the answer are the
caller's to charge (``mycelium_mcp/read_budget.py`` charges them). And a
window of one character may exceed a budget smaller than that character's
encoding (six bytes at most), since an empty window would hand back its own
cursor and a reader following it would never end.
"""

from __future__ import annotations

import enum
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from mycelium_core.concurrency import raise_stale_version
from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.operations import paging
from mycelium_core.operations.paging import decode_cursor, encode_cursor
from mycelium_core.services.text_patch import body_sha256

#: What one MCP read may carry of free text, in bytes on the wire
#: (:func:`wire_bytes`), all of its texts together. Below the ~95 kB a client
#: was seen refusing (field report, 2026-11-25) by a wide margin, and equal
#: to what ``garden_review_read`` already gave its sources: a result stays
#: in the caller's context for the rest of the session (ADR-0064), so the
#: margin is not waste.
READ_BUDGET_BYTES = 24_000

#: How much of the digest a cursor carries: enough that an edit is never
#: mistaken for the same text, short enough to keep the cursor small.
_DIGEST_CHARS = 16


class TextKind(enum.StrEnum):
    """Which text a cursor continues, so ``read_text`` knows what to load.
    The values travel inside every cursor, which is why they are short.
    Here, not in the MCP adapter, because the hub makes cursors too: a
    composed context cuts the texts it quotes and says where each goes on."""

    task = "task"  # a task's description
    comment = "comment"  # a comment's body
    part = "part"  # a note part's body
    summary = "summary"  # a note's summary
    turn = "turn"  # a conversation turn's content
    memo = "memo"  # a time entry's memo
    # A long text of a revision's snapshot, addressed by the revision and by
    # where in the snapshot it stands (``snapshot``).
    task_revision = "trev"
    comment_revision = "crev"
    note_revision = "nrev"
    # A field of a text with several, addressed by the row and the field's
    # path in the answer that showed it (``Mark.anchor``): a handoff's
    # sections by its task and its part, an escalation's question by the
    # escalation, a person's decision's reason by the decision.
    handoff = "hoff"
    escalation = "esc"
    decision = "pdec"
    # The quoted, original and proposed texts of a comment, by the comment
    # and the field; an item of a task's checklist.
    comment_field = "cfld"
    checklist = "chk"
    # A note of a check's report (an assertion's or an attack's), by the
    # check and the note's path in the report.
    verification = "vrf"
    # A text of a task's contract, by the task and its path in the revision in
    # force or in the history: an assertion, a section, or the description a
    # prose contract was read from.
    contract = "cont"


@dataclass(frozen=True)
class Window:
    """``text`` is ``whole[start:end]``; ``truncated`` when it is not all
    of it, and then ``next_start`` is where the next window begins (None
    once the window reaches the end). ``total_bytes`` is the size of the
    whole text in UTF-8, which is what an answer reports as its ``K_bytes``;
    every budget decision is in :attr:`wire_bytes`."""

    text: str
    start: int
    end: int
    total_bytes: int
    total_chars: int

    @property
    def truncated(self) -> bool:
        return self.start > 0 or self.end < self.total_chars

    @property
    def next_start(self) -> int | None:
        return self.end if self.end < self.total_chars else None

    @property
    def wire_bytes(self) -> int:
        """What the window costs on the wire (:func:`wire_bytes`)."""
        return wire_bytes(self.text)


def wire_bytes(text: str) -> int:
    """What ``text`` costs on the wire: the bytes of its JSON encoding as the
    gateway writes it (``ensure_ascii=False``), without the two quotes."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8", "surrogatepass")) - 2


def wire_size(value: Any) -> int:
    """What ``value`` costs on the wire, whole: compact JSON, raw UTF-8, as
    the gateway writes an answer."""
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode(
            "utf-8", "surrogatepass"
        )
    )


#: What a page keeps beside its rows for the envelope it travels in: the
#: keys ``items``, ``next_cursor`` and ``truncated`` and a keyset cursor of
#: a timestamp and an id (about 100 bytes, measured on ``encode_cursor``).
_PAGE_ENVELOPE_BYTES = 256


def page[Row](
    rows: Sequence[Row],
    *,
    budget: int | None,
    as_written: Callable[[Row], Any],
    key: Callable[[Row], list[Any]],
    limit: int = 0,
    beside: int = 0,
) -> tuple[list[Row], str | None, bool]:
    """A page of ``rows`` (already in keyset order, fetched as ``limit``+1
    when a limit is given) that fits ``budget`` bytes, as ``(items,
    next_cursor, truncated)`` with the cursor of ``paging.page``.

    Rows cost what they cost: each is charged :func:`wire_size` of
    ``as_written(row)``, the row as the answer writes it, and the page ends
    before the first row that would take the page past ``budget`` less
    ``beside`` (what the answer carries besides its rows) and the page's
    own envelope. ``limit`` still bounds the count when the caller asks for
    fewer. A page holds one row at least: a row larger than the budget is a
    page of its own, and the read budget windows its texts as it windows any
    answer's.

    ``budget`` is the reader's, not the list's: an MCP answer has
    ``READ_BUDGET_BYTES`` (``OpCtx.page_bytes``), a REST answer, which the
    web reads whole, has None, and then only ``limit`` bounds the page.

    Counting rows was the rule before, and rows of one list were measured
    from 400 bytes to 1,600: 250 tasks titled in four-byte characters made
    one ``work_digest`` answer of 399,782 bytes.

    What ``key`` must be, for every row to be on exactly one page: the
    order ``rows`` come in, total (no two rows share a key: end it with an
    id), and made of what no write changes once the row exists (a creation
    time, an ordinal, an id). A key that moves lets a row pass the cursor
    between two pages and be read on none: ``work_digest`` ordered by
    latest activity lost a task that was commented on during the walk
    (task 0fa73a5c). A list whose membership can grow behind the cursor
    must also fix the instant it is read as of, in the cursor
    (``work_digest``'s ``as_of``); one whose new rows can only come after
    the last key (comments by creation time) needs not.

    What this does not cover: the cost is the row as written before an MCP
    answer drops its empty fields, so a page can be smaller than the budget
    allows, never larger; and a row written by a transaction that was still
    open when a page passed its key, with a creation time before that key,
    is on no page, as with any keyset over server timestamps."""
    items, _, _ = paging.page(list(rows), limit, key)
    if budget is not None:
        room = budget - beside - _PAGE_ENVELOPE_BYTES
        spent = 0
        for n, row in enumerate(items):
            # the comma between two rows
            spent += wire_size(as_written(row)) + 1
            if spent > room and n > 0:
                items = items[:n]
                break
    truncated = len(items) < len(rows)
    next_cursor = encode_cursor(key(items[-1])) if (truncated and items) else None
    return items, next_cursor, truncated


def window(whole: str, *, start: int = 0, budget: int = READ_BUDGET_BYTES) -> Window:
    """The longest piece of ``whole`` from ``start`` whose :func:`wire_bytes`
    fit ``budget``, ending after its last newline outside a markdown code
    block, or after its last newline when there is none outside one. A
    budget of zero gives an empty window, which is how a reading that has
    spent its budget still says a text is there."""
    total_chars = len(whole)
    total_bytes = len(whole.encode("utf-8", "surrogatepass"))
    if start < 0 or start > total_chars:
        raise ValueError("window start outside the text")
    if budget <= 0:
        return Window("", start, start, total_bytes, total_chars)
    # Every character costs at least one byte on the wire, so ``budget``
    # characters hold the answer. The cost of a prefix grows with its
    # length, so the longest one that fits is found by bisection, each step
    # measured by the encoder the gateway uses rather than by a second
    # model of JSON escaping here.
    piece = whole[start : start + budget]
    if wire_bytes(piece) > budget:
        fits, over = 0, len(piece)
        while over - fits > 1:
            mid = (fits + over) // 2
            if wire_bytes(piece[:mid]) <= budget:
                fits = mid
            else:
                over = mid
        # At least one character, though it be wider than what was asked: an
        # empty window hands back its own cursor, and a client that follows
        # it never ends.
        piece = piece[: max(fits, 1)]
    end = start + len(piece)
    if end < total_chars:
        end = start + _cut_point(piece, fence=_fence_at(whole, start))
    return Window(whole[start:end], start, end, total_bytes, total_chars)


def _fence_opener(line: str) -> str | None:
    """The fence a markdown line opens or closes (three backticks or three
    tildes, after at most three spaces of indent), or None."""
    body = line.lstrip(" ")
    if len(line) - len(body) > 3:
        return None
    for mark in ("```", "~~~"):
        if body.startswith(mark):
            return mark
    return None


def _fence_step(fence: str | None, line: str) -> str | None:
    """The fence still open after ``line``: a line of the open fence's kind
    closes it, a fence of either kind opens one when none is open, and
    anything else, a tilde line inside a backtick block included, leaves it
    as it was."""
    mark = _fence_opener(line)
    if mark is None:
        return fence
    if fence is None:
        return mark
    return None if mark == fence else fence


def _fence_at(whole: str, start: int) -> str | None:
    """The code fence open where ``start`` is, which is a line start in
    every window this module cuts after the first."""
    fence: str | None = None
    for line in whole[:start].split("\n"):
        fence = _fence_step(fence, line)
    return fence


def _cut_point(piece: str, *, fence: str | None) -> int:
    """Where a window that cannot hold the rest of the text ends, as an
    offset into ``piece``: after the last line end at which no code fence is
    open, so a reader is not handed a code block without its closing fence
    (or the next window one without its opening); failing that after the
    last line end, when one code block is longer than the window; failing
    that the whole piece, when one line is."""
    last_line_end = -1
    last_outside = -1
    pos = 0
    # Lines are what ``\n`` ends, the only separator a window cuts after:
    # ``splitlines`` would also split on a form feed or U+2028.
    for line in piece.split("\n")[:-1]:
        pos += len(line) + 1
        fence = _fence_step(fence, line)
        last_line_end = pos
        if fence is None:
            last_outside = pos
    if last_outside > 0:
        return last_outside
    if last_line_end > 0:
        return last_line_end
    return len(piece)


def shares(sizes: Sequence[int], budget: int = READ_BUDGET_BYTES) -> list[int]:
    """Split ``budget`` among texts of ``sizes`` bytes so that every text
    that fits its fair share is whole and the rest split what is left
    evenly: a short source does not waste the room a long one needs."""
    out = [0] * len(sizes)
    left = budget
    pending = sorted(range(len(sizes)), key=lambda i: sizes[i])
    while pending:
        fair = left // len(pending)
        i = pending.pop(0)
        out[i] = min(sizes[i], fair)
        left -= out[i]
    return out


def cursor(w: Window, digest: str, address: Sequence[str] = ()) -> str | None:
    """The cursor that continues after ``w`` on the text whose SHA-256 is
    ``digest``, or None when ``w`` reached the end. ``address`` names the
    text for a reader that serves more than one (which kind, which row), and
    :func:`resume` refuses the cursor anywhere else."""
    if w.next_start is None:
        return None
    return encode_cursor([*address, w.next_start, digest[:_DIGEST_CHARS]])


def cursor_at(whole: str, start: int, kind: TextKind, ref: str) -> str:
    """The cursor that reads ``whole`` on from ``start``, addressed as the
    text of ``kind`` that ``ref`` names: what a composer that quoted the
    first ``start`` characters of a text gives for the rest, which
    ``read_text`` takes like any cursor an answer gave."""
    return encode_cursor([kind.value, ref, start, body_sha256(whole)[:_DIGEST_CHARS]])


def address(token: str, *, length: int, operation: str) -> tuple[str, ...]:
    """The first ``length`` values of a cursor, the address of the text it
    was cut from, before anything is read: a reader that serves several
    kinds of text needs it to know which text to load and check."""
    try:
        raw = decode_cursor(token)
    except ValueError as exc:
        raise _invalid(operation) from exc
    head = raw[:length]
    if len(raw) != length + 2 or not all(isinstance(v, str) for v in head):
        raise _invalid(operation)
    return tuple(head)


def resume(
    token: str | None,
    whole: str,
    *,
    version: int | None,
    operation: str,
    address: Sequence[str] = (),
) -> int:
    """Where the window a cursor names starts, after checking the cursor was
    cut from ``whole`` as it is now, at ``address``. None starts at the
    beginning. A cursor from an earlier text is a stale read:
    ``concurrency.stale_version`` with ``version`` (without one for a text
    whose row has none), so the caller re-reads from the start. A cursor
    issued for another address is not one this read issued, whatever its
    offset."""
    if token is None:
        return 0
    try:
        raw = decode_cursor(token)
    except ValueError as exc:
        raise _invalid(operation) from exc
    n = len(address)
    if len(raw) != n + 2 or raw[:n] != list(address):
        raise _invalid(operation)
    start, digest = raw[n], raw[n + 1]
    if not isinstance(start, int) or isinstance(start, bool) or not isinstance(digest, str):
        raise _invalid(operation)
    if body_sha256(whole)[:_DIGEST_CHARS] != digest:
        raise_stale_version(version)
    if not 0 <= start <= len(whole):
        raise _invalid(operation)
    return start


def _invalid(operation: str) -> UnprocessableError:
    return UnprocessableError(
        MessageCode.OPERATION_INVALID_ARGUMENT,
        operation=operation,
        detail="cursor: not one this read issued",
    )


__all__ = [
    "READ_BUDGET_BYTES",
    "TextKind",
    "Window",
    "address",
    "cursor",
    "cursor_at",
    "page",
    "resume",
    "shares",
    "window",
    "wire_bytes",
    "wire_size",
]
