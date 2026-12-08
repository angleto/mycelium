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

Where the cut happens is the point of this module. A tool does not cut:
its serializer wraps a long text in :class:`Long`, which is a ``str`` that
also says where the rest of it is read, and :func:`render` spends the
budget over the whole answer after the tool returns. :class:`Registry`, the
FastMCP every tool is registered on, applies :func:`render` to each tool as
it is added, so a tool cannot be reached on either transport, the gateway's
``execute_tool`` or stdio, without it. A tool bound to an operation does
not see :class:`Long` at all: it names the texts of the operation's answer
by path (:class:`Mark`) and the binding wraps them.

What it does not cover. The budget is on the texts, not on the rows around
them: a list of many short rows is as long as its rows, which is paging's
business, and every cut text adds its markers (about 150 bytes with a
cursor) to its row. A text a serializer leaves as a plain ``str`` is not
budgeted; ``core/tests/test_read_budget.py`` walks the registry for those
and names the ones still open. The cut is presentation, not data: the
operations return whole texts, and the web, which renders them, reads them
whole.
"""

from __future__ import annotations

import enum
import functools
import inspect
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import Icon, ToolAnnotations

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
        self.left -= w.bytes
        out: dict[str, Any] = {key: w.text}
        if not w.truncated:
            return out
        out[f"{key}_truncated"] = True
        out[f"{key}_bytes"] = w.total_bytes
        if text.kind is not None and text.ref is not None and w.next_start is not None:
            out[text.cursor_key or f"{key}_cursor"] = text_window.cursor(
                w, text.digest or body_sha256(text), (text.kind.value, text.ref)
            )
        return out


def render(result: Any) -> Any:
    """``result`` with every :class:`Long` in it cut to one shared budget,
    in the order the answer lists them, and every cut declared."""
    return _Budget().walk(result)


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


class Registry(FastMCP):
    """The registry of every Mycelium tool, each one rendered.

    FastMCP builds a tool's schema from the function it is given, so that
    is still the tool's own function; what is replaced afterwards is the
    callable both transports run (``Tool.run`` on stdio, ``tool.fn`` in the
    gateway). ``functools.wraps`` keeps the signature the gateway checks
    arguments against. The decorator hands back that same rendered
    callable, so a Python caller of a tool (the tests, the evaluation
    scenarios) reads what a client reads."""

    def tool(
        self,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons: list[Icon] | None = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        register = super().tool(
            name,
            title=title,
            description=description,
            annotations=annotations,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            register(fn)
            added = self._tool_manager.get_tool(name or fn.__name__)
            return added.fn if added is not None else fn

        return decorator

    def add_tool(
        self,
        fn: Callable[..., Any],
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons: list[Icon] | None = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> None:
        tool = self._tool_manager.add_tool(
            fn,
            name=name,
            title=title,
            description=description,
            annotations=annotations,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )
        tool.fn = budgeted(tool.fn)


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
    "Long",
    "Mark",
    "Registry",
    "TextKind",
    "budgeted",
    "cap",
    "long",
    "mark",
    "render",
]
