"""The byte budget of one MCP answer, spent in one place for every tool.

A note part, a task description and a comment may each be up to 1 MiB, and
a client refuses a tool result long before that: on 2026-11-25 notes of 95
to 137 kB could not be read at all, and on 2026-12-08 ``work_digest`` over
one task with a 124 kB description and three comments as long answered
513,059 bytes, ``get_task`` with ``full_description`` 128,629 and
``task_pull`` 129,046. So every long text an answer carries is spent from
one budget (``text_window.READ_BUDGET_BYTES``), in the order the answer
lists it, and a text the budget does not hold whole says so beside itself,
under its own key ``K``:

- ``K_truncated`` and the whole text's ``K_bytes``;
- ``K_cursor`` when there is more to read, for ``read_text(cursor=...)``,
  which returns the next window. A note part's cursor is ``next_cursor``,
  the name it has had since note text was first windowed, and
  ``get_note_part`` reads it too. The windows joined in order are the text
  exactly, and a cursor read after the text changed is
  ``concurrency.stale_version``, never a splice of two revisions.

A recalled memory's ``text`` is cut from the same kind of budget by its own
tool (:func:`memories`), under the ``text_truncated`` and ``text_chars`` its
snippet cap already speaks. A problem report is one text in reading order, its
body and then its messages, none of which is ever rewritten, so it is read on
by position (:func:`report`): ``next_offset`` counts the characters given so
far, and the reading tools take it back as ``offset``.

Where the cut happens is the point of this module. A tool does not cut:
its serializer wraps a long text in :class:`Long`, which is a ``str`` that
also says where the rest of it is read, and :func:`render` spends the
budget over the whole answer after the tool returns. The registry every tool
is added to (``worker_arg.Registry``) applies :func:`budgeted` to each as it
is added, so a tool cannot be reached on any surface without it. A tool bound to an operation does
not see :class:`Long` at all: it names the texts of the operation's answer
by path (:class:`Mark`) and the binding wraps them.

What it does not cover. The budget is on the texts, not on the rows around
them: a list of many short rows is as long as its rows, which is paging's
business. A cut never makes an answer longer: a text no longer than what
would be left of it with its markers goes whole. A text a serializer leaves
as a plain ``str`` is not budgeted; ``core/tests/test_read_budget.py`` walks
the registry for those and names the ones still open. The cut is
presentation, not data: the operations return whole texts, and the web, which
renders them, reads them whole.
"""

from __future__ import annotations

import enum
import functools
import inspect
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from mycelium_core import text_window
from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.services.text_patch import body_sha256

#: The ceiling of one answer's texts, and of any budget a caller asks for.
READ_BUDGET_BYTES = text_window.READ_BUDGET_BYTES


class TextKind(enum.StrEnum):
    """Which text a cursor continues, so ``read_text`` knows what to load.
    The values travel inside every cursor, which is why they are short."""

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


class Long(str):
    """A text an answer carries, and how the rest of it is read.

    A ``str`` so that every reader that is not :func:`render` (a Python
    caller of the tool function, a test, ``json.dumps``) sees the text it
    always saw. Any operation on it (a slice, a join) returns a plain
    ``str``: the marker belongs to the text as read, not to what is made of
    it.

    ``kind`` and ``ref`` address the text for ``read_text``; without them a
    cut text says how long it is and has no cursor of its own (a note's
    transcript, whose parts reach every byte of it). ``start`` is where the
    window begins, for a reading that continues. ``cap`` bounds this text
    below what is left of the answer's budget, for a short head by default
    (``get_task``) or a caller that asked for less. ``digest`` is the
    SHA-256 of the whole text when the row already has it."""

    kind: TextKind | None
    ref: str | None
    start: int
    cap: int | None
    digest: str | None
    cursor_key: str | None

    def __new__(
        cls,
        value: str,
        *,
        kind: TextKind | None = None,
        ref: str | None = None,
        start: int = 0,
        cap: int | None = None,
        digest: str | None = None,
        cursor_key: str | None = None,
    ) -> Long:
        self = super().__new__(cls, value)
        self.kind = kind
        self.ref = ref
        self.start = start
        self.cap = cap
        self.digest = digest
        self.cursor_key = cursor_key
        return self


def long(
    value: str | None,
    kind: TextKind | None = None,
    ref: object = None,
    **fields: Any,
) -> Long | None:
    """``value`` as a :class:`Long`, or None when there is no text."""
    if value is None:
        return None
    return Long(value, kind=kind, ref=None if ref is None else str(ref), **fields)


def snapshot(value: Any, kind: TextKind, revision_id: object, at: str = "") -> Any:
    """A revision's snapshot with each text in it as a :class:`Long`,
    whatever the entity and however deep: addressed by the revision and the
    path to it, so ``read_text`` finds it again (:func:`in_snapshot`)."""
    if isinstance(value, dict):
        return {k: snapshot(v, kind, revision_id, f"{at}/{k}") for k, v in value.items()}
    if isinstance(value, list):
        return [snapshot(v, kind, revision_id, f"{at}/{i}") for i, v in enumerate(value)]
    return Long(value, kind=kind, ref=f"{revision_id}{at}") if isinstance(value, str) else value


def in_snapshot(value: Any, path: Sequence[str]) -> str | None:
    """The text at ``path`` of a snapshot, or None when there is none there."""
    for step in path:
        if isinstance(value, dict):
            value = value.get(step)
        elif isinstance(value, list) and step.isdecimal() and int(step) < len(value):
            value = value[int(step)]
        else:
            return None
    return value if isinstance(value, str) else None


class Composed(dict[str, Any]):
    """A part of an answer composed within a budget of its own, which says
    itself what it left out (the start context of a task): never cut here, and
    charged first, so the answer's one budget covers it. Beside a brief that
    spent the whole budget again, taking a task answered 45 kB."""


#: What the texts of an answer keep however much a composed part took: enough
#: to say what each is, with its cursor for the rest.
_FLOOR_BYTES = 1_200


def _composed_bytes(node: Any) -> int:
    if isinstance(node, Composed):
        return len(json.dumps(node, ensure_ascii=False).encode())
    if isinstance(node, dict):
        return sum(_composed_bytes(v) for v in node.values())
    return 0


class _Budget:
    """What is left of one answer's budget, spent text by text."""

    def __init__(self, total: int = READ_BUDGET_BYTES) -> None:
        self.left = total

    def walk(self, node: Any) -> Any:
        if isinstance(node, dict):
            out: dict[Any, Any] = {}
            for key, value in node.items():
                if isinstance(value, Long):
                    out.update(self.cut(str(key), value))
                else:
                    out[key] = self.walk(value)
            return out
        if isinstance(node, list | tuple):
            return [self.walk(v) for v in node]
        if isinstance(node, Long):
            # Not under a key, so there is nowhere to say it was cut: it
            # goes whole. No serializer puts one there; the registry walk
            # in the tests would show the text as unbudgeted if one did.
            return str(node)
        return node

    def cut(self, key: str, text: Long) -> dict[str, Any]:
        budget = self.left if text.cap is None else min(self.left, text.cap)
        w = text_window.window(text, start=text.start, budget=budget)
        out: dict[str, Any] = {key: w.text}
        if not w.truncated:
            self.left -= w.bytes
            return out
        out[f"{key}_truncated"] = True
        out[f"{key}_bytes"] = w.total_bytes
        if text.kind is not None and text.ref is not None and w.next_start is not None:
            out[text.cursor_key or f"{key}_cursor"] = text_window.cursor(
                w, text.digest or body_sha256(text), (text.kind.value, text.ref)
            )
        # What the reader pays is the markers too: 500 descriptions of 200
        # bytes, cut to nothing, answered more than the same rows whole.
        spent = len(json.dumps(out, ensure_ascii=False).encode())
        if text.start == 0 and w.total_bytes <= spent:
            self.left -= w.total_bytes
            return {key: str(text)}
        self.left -= spent
        return out

    def text(self, row: dict[str, Any], key: str) -> dict[str, Any]:
        """``row[key]`` cut in place, for a tool that windows its own answer."""
        if row.get(key):
            row.update(self.cut(key, Long(row[key])))
        return row


def memories(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recalled memories, in rank order. ``snippet_chars`` caps each text and
    may be lifted, and a page holds up to a hundred: the answer is bounded
    whatever the caller asks."""
    budget = _Budget()
    for row in rows:
        whole = row["text"]
        budget.text(row, "text")
        if row.pop("text_bytes", None) is not None and row.get("text_chars") is None:
            row["text_chars"] = len(whole)
    return rows


def render(result: Any) -> Any:
    """``result`` with every :class:`Long` in it cut to one shared budget,
    in the order the answer lists them, and every cut declared."""
    return _Budget(max(_FLOOR_BYTES, READ_BUDGET_BYTES - _composed_bytes(result))).walk(result)


def report(data: dict[str, Any], *, offset: int = 0) -> dict[str, Any]:
    """A problem report from ``offset`` characters into its body and
    messages. A text already given whole is left out; when the budget ends
    first, ``next_offset`` is where to go on and ``messages_left`` how many
    messages were not reached at all."""
    budget = _Budget()
    messages = data.get("messages") or []
    at = max(offset, 0)
    kept: list[dict[str, Any]] = []
    position = 0
    for index, row in enumerate([data, *messages]):
        text = row["body"]
        end = position + len(text)
        if at and end <= at:
            if row is data:
                del data["body"]
            position = end
            continue
        w = text_window.window(text, start=max(at - position, 0), budget=budget.left)
        if row is not data and text and not w.text:
            # The budget ended exactly at this message.
            data["next_offset"], data["messages_left"] = position, len(messages) - index + 1
            break
        budget.left -= w.bytes
        row["body"] = w.text
        if row is not data:
            kept.append(row)
        if w.next_start is not None:
            row["body_truncated"] = True
            data["next_offset"] = position + w.next_start
            data["messages_left"] = len(messages) - index
            break
        position = end
    data["messages"] = kept
    return data


def reports(data: dict[str, Any]) -> dict[str, Any]:
    """A reporter's list: each body from its start, whole in ``report_read``."""
    budget = _Budget()
    for row in data["reports"]:
        budget.text(row, "body")
    return data


def cap(requested: int | None, *, operation: str) -> int:
    """The budget a caller asked for, held to the ceiling. Asking for more
    than the ceiling gets the ceiling: the ceiling protects the client, not
    the server, so a larger figure is a caller that does not know it, and
    the answer states the budget it was given. Zero or less is refused,
    since a window of nothing never makes progress."""
    if requested is None:
        return READ_BUDGET_BYTES
    if requested <= 0:
        raise UnprocessableError(
            MessageCode.OPERATION_INVALID_ARGUMENT,
            operation=operation,
            detail="max_bytes: must be at least 1",
        )
    return min(requested, READ_BUDGET_BYTES)


def budgeted(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` with its answer rendered. Sync stays sync: FastMCP decided
    how to call the tool when it was added, from the function it was
    given."""
    if getattr(fn, "__budgeted__", False):
        return fn
    if inspect.iscoroutinefunction(fn):

        async def run_async(*args: Any, **kwargs: Any) -> Any:
            return render(await fn(*args, **kwargs))

        wrapped: Callable[..., Any] = functools.wraps(fn)(run_async)
    else:

        def run_sync(*args: Any, **kwargs: Any) -> Any:
            return render(fn(*args, **kwargs))

        wrapped = functools.wraps(fn)(run_sync)
    wrapped.__budgeted__ = True  # type: ignore[attr-defined]
    return wrapped


# --------------------------------------------------------------------------
# Texts of an operation's answer, named by path
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Mark:
    """A long text in an operation's dumped answer: ``path`` is the keys
    down to it, ``*`` for every element of a list. ``ref`` is the key, in
    the same row, of the id that addresses it for ``kind``; a row where
    that key is empty is not this kind of text and is left for another
    mark. ``digest`` is the key of the row's SHA-256 of it, if any."""

    path: tuple[str, ...]
    kind: TextKind | None = None
    ref: str | None = None
    digest: str | None = None
    cursor_key: str | None = None


def mark(data: Any, marks: Sequence[Mark]) -> Any:
    """Wrap the texts ``marks`` name in :class:`Long`, in place."""
    for m in marks:
        _mark(data, m, m.path)
    return data


def _mark(node: Any, m: Mark, path: tuple[str, ...]) -> None:
    head, rest = path[0], path[1:]
    if head == "*":
        if isinstance(node, list):
            for item in node:
                _mark(item, m, rest)
        return
    if not isinstance(node, dict):
        return
    if rest:
        _mark(node.get(head), m, rest)
        return
    text = node.get(head)
    if not isinstance(text, str) or isinstance(text, Long):
        return
    ref = node.get(m.ref) if m.ref is not None else None
    if m.ref is not None and not ref:
        return
    node[head] = Long(
        text,
        kind=m.kind,
        ref=None if ref is None else str(ref),
        digest=node.get(m.digest) if m.digest is not None else None,
        cursor_key=m.cursor_key,
    )


__all__ = [
    "READ_BUDGET_BYTES",
    "Composed",
    "Long",
    "Mark",
    "TextKind",
    "budgeted",
    "cap",
    "in_snapshot",
    "long",
    "mark",
    "memories",
    "render",
    "report",
    "reports",
    "snapshot",
]
