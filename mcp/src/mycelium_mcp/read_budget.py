"""The byte budget of one MCP answer, spent in one place for every tool.

A note part, a task description and a comment may each be up to 1 MiB, and
a client refuses a tool result long before that: on 2026-11-25 notes of 95
to 137 kB could not be read at all, and on 2026-12-08 ``work_digest`` over
one task with a 124 kB description and three comments as long answered
513,059 bytes, ``get_task`` with ``full_description`` 128,629 and
``task_pull`` 129,046. So every string an answer carries is spent from one
budget (``text_window.READ_BUDGET_BYTES``), counted in bytes as the wire
carries them (``text_window.wire_bytes``: JSON, a quote two bytes, a control
character six), and a text the budget does not hold whole says so beside
itself, under its own key ``K``:

- ``K_truncated`` and the whole text's ``K_bytes`` (its UTF-8 size);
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
far, and the reading tools take it back as ``offset``. These, the start
context of a task and ``garden_review_read`` compose their answers within
budgets of their own (:class:`Composed`).

Where the cut happens is the point of this module. A tool does not cut:
:func:`render` spends the budget over the whole answer after the tool
returns, and the registry every tool is added to (``worker_arg.Registry``)
applies :func:`budgeted` to each as it is added, so a tool cannot be reached
on any surface without it. The render sees every string, whatever its key
and wherever it stands, so no answer is unbounded by construction: no list
of field names decides what is a text. What a serializer adds is the way
on: it wraps a long text in :class:`Long`, a ``str`` that also says where
the rest of it is read, and a tool bound to an operation names those texts
by path instead (:class:`Mark`). A string with no cursor that does not fit
is still cut and declared, but the rest of it is lost for that read, so the
render logs a warning naming the tool and where the text stood, and the
tests fail on it (the root conftest's ``_no_text_cut_without_a_cursor``).
Then the render measures the whole answer on the wire. One past the budget
and :data:`ANSWER_ENVELOPE_BYTES` is long because of its rows, so its lists
are cut to the rows that fit, whole, each with the way to the others
(``row_pages``): the same answer from the next row, on a tool that only
reads. So is a list some of whose texts were cut with no cursor, since fewer
rows give each text its room. What is still past the envelope after that, or
a list cut in the answer of a tool that writes, which nothing goes on with,
is logged the same way and fails the test too.

The order is the answer's, in two passes: first the strings nothing else
reads on, then the :class:`Long` texts, which take what is left. A text
that can be read on loses least by being cut, and before this order a
title after a full window would have been the one cut.

What it does not cover. A plain string no longer than a title
(``_SHORT_BYTES``) is charged and never cut, and a cut never makes an answer
longer, since a text no longer than what would be left of it with its markers
goes whole: what bounds a list of them is the cut of its rows. Keys are not
charged, being names the code chose, so an object used as a map, whose keys
are data, is bounded by nothing here: the render logs the answer it makes too
long. A :class:`Composed` part that declares its size is bounded by the
budget it was composed in, not by this one. An element of a list has nowhere
beside it to say it was cut:
the object holding the list says it under the list's key, with no cursor.
The cut is presentation, not data: the operations return whole texts, and
the web, which renders them, reads them whole.
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mycelium_core import text_window
from mycelium_core.errors import DomainError, UnprocessableError, jsonable_params
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode
from mycelium_core.i18n import render as render_sentence
from mycelium_core.services.text_patch import body_sha256
from mycelium_core.text_window import TextKind
from mycelium_mcp import row_pages, scope_gate
from mycelium_mcp.row_pages import Rows

#: The ceiling of one answer's texts, and of any budget a caller asks for.
READ_BUDGET_BYTES = text_window.READ_BUDGET_BYTES

#: What a whole answer may carry past ``READ_BUDGET_BYTES`` before the render
#: calls it unbounded: what the budget does not charge (keys, ids, numbers,
#: the markers of the texts it cut) around texts that spent all of it.
ANSWER_ENVELOPE_BYTES = 8_000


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
    itself what it left out (the start context of a task, a problem report, a
    recalled memory, a garden reading): never cut here, and charged first, so
    the answer's one budget covers it. Beside a brief that spent the whole
    budget again, taking a task answered 45 kB. What makes that safe is the
    composer's, not this module's: it gives no text whole past its budget,
    and cuts each with the cursor that reads it on. The start context of a
    task gave a checker its handoff and the send-back whole, and a take
    answered 446,682 bytes (task 0fa73a5c).

    ``declared_bytes`` is the size on the wire the composer holds the part
    to, when it holds it to one: the render measures the part against it
    and logs one past it as a warning naming the tool, which fails the test
    in which it happened. A list beside the text that its budget did not
    charge is what it catches: the start context's list of what it left
    out made a take answer 39,005 bytes (task 0fa73a5c)."""

    def __init__(self, data: dict[str, Any], *, declared_bytes: int | None = None) -> None:
        super().__init__(data)
        self.declared_bytes = declared_bytes

    def like(self, data: dict[str, Any]) -> Composed:
        """A part of the same kind holding ``data``."""
        return Composed(data, declared_bytes=self.declared_bytes)


class _Fitted(list[Any]):
    """The rows of a :class:`row_pages.Rows` the answer keeps, sized already
    and charged first, like a composed part: rows of names and lines, whose
    strings are not cut again."""


def _composed_past(node: Any) -> list[tuple[int, int]]:
    """``(size, declared)`` of each composed part past what it declares."""
    if isinstance(node, Composed):
        size = text_window.wire_size(node)
        declared = node.declared_bytes
        return [(size, declared)] if declared is not None and size > declared else []
    if isinstance(node, dict):
        return [p for v in node.values() for p in _composed_past(v)]
    if isinstance(node, list | tuple):
        return [p for v in node for p in _composed_past(v)]
    return []


#: What the texts of an answer keep however much a composed part took: enough
#: to say what each is, with its cursor for the rest.
_FLOOR_BYTES = 1_200

#: A plain string no longer than this on the wire is a name or a line, not a
#: text: charged like every other, never cut. The widest column the hub calls
#: a name (a task's or a note's title, ``String(300)``) is 1,200 bytes in
#: four-byte characters, so a page of many titled rows over the budget comes
#: back with its titles, which is paging's business; anything longer that a
#: serializer left plain is a text, and is cut when it does not fit.
_SHORT_BYTES = 1_200

_log = logging.getLogger("mycelium.mcp.read_budget")


def _members(members: dict[str, Any]) -> int:
    """What the members of an object cost on the wire, without its braces."""
    return text_window.wire_size(members) - 2


def _composed_bytes(node: Any) -> int:
    if isinstance(node, Composed | _Fitted):
        return text_window.wire_size(node)
    if isinstance(node, dict):
        return sum(_composed_bytes(v) for v in node.values())
    if isinstance(node, list | tuple):
        return sum(_composed_bytes(v) for v in node)
    return 0


@dataclass
class _Slot:
    """A string of the answer, where it stands and what was decided for it.
    ``key`` is None for an element of a list, whose cut is declared on the
    object holding the list, under the list's own key."""

    text: str
    key: str | None
    path: str
    members: dict[str, Any] | None = None
    cut: bool = False


class _Budget:
    """What is left of one answer's budget, spent string by string, in bytes
    on the wire. ``uncursored`` is where each text cut with no cursor stood."""

    def __init__(self, total: int = READ_BUDGET_BYTES) -> None:
        self.left = total
        self.uncursored: list[str] = []

    # -- one string ---------------------------------------------------------

    def cut(self, key: str, text: str) -> dict[str, Any]:
        """``text`` under ``key``, whole or cut to what is left and declared.
        A :class:`Long` is held to its ``cap`` and continued from its
        ``start``, and carries a cursor when it is addressed."""
        is_long = isinstance(text, Long)
        start = text.start if isinstance(text, Long) else 0
        cap = text.cap if isinstance(text, Long) else None
        whole = {key: str(text)}
        if not is_long and text_window.wire_size(str(text)) - 2 <= _SHORT_BYTES:
            self.left -= _members(whole)
            return whole
        budget = self.left if cap is None else min(self.left, cap)
        w = text_window.window(text, start=start, budget=budget)
        out: dict[str, Any] = {key: w.text}
        if not w.truncated:
            self.left -= _members(out)
            return out
        out[f"{key}_truncated"] = True
        out[f"{key}_bytes"] = w.total_bytes
        cursor = None
        if isinstance(text, Long) and text.kind is not None and text.ref is not None:
            cursor = text_window.cursor(
                w, text.digest or body_sha256(text), (text.kind.value, text.ref)
            )
            if cursor is not None:
                out[text.cursor_key or f"{key}_cursor"] = cursor
                need = scope_gate.lacking("read_text", {"cursor": cursor})
                if need is not None:
                    # The rest is another scope's to read: said, with the
                    # cursor a caller who is given it can use.
                    out[f"{key}_needs"] = [need]
        # What the reader pays is the markers too, so a cut is compared with
        # the whole in the same unit: 500 descriptions of 200 bytes, cut to
        # nothing, answered more than the same rows whole.
        spent = _members(out)
        if start == 0 and _members(whole) <= spent:
            self.left -= _members(whole)
            return whole
        self.left -= spent
        if not is_long and cursor is None:
            self.uncursored.append(key)
        return out

    def _cut_element(self, slot: _Slot) -> None:
        """An element of a list: nowhere beside it to say it was cut, so the
        object holding the list says it, and no cursor can be given."""
        text = slot.text
        start = text.start if isinstance(text, Long) else 0
        cost = text_window.wire_bytes(text[start:]) + 2
        if (not isinstance(text, Long) and cost - 2 <= _SHORT_BYTES) or cost <= self.left:
            self.left -= cost
            slot.members = {"": text[start:]}
            return
        w = text_window.window(text, start=start, budget=self.left)
        self.left -= w.wire_bytes + 2
        slot.members, slot.cut = {"": w.text}, True
        self.uncursored.append(slot.path)

    def text(self, row: dict[str, Any], key: str) -> dict[str, Any]:
        """``row[key]`` cut in place, for a tool that windows its own answer."""
        if row.get(key):
            row.update(self.cut(key, Long(row[key])))
        return row

    # -- a whole answer -----------------------------------------------------

    def spend(self, result: Any) -> Any:
        """``result`` with every string in it charged, in two passes in the
        order the answer lists them: first the strings no cursor continues,
        then the :class:`Long` texts, which take what is left. A text that
        cannot be read on elsewhere is the one that most needs the room; one
        that can is cut with its cursor."""
        slots: list[_Slot] = []
        skeleton = self._collect(result, slots, "")
        for wanted in (False, True):
            for slot in slots:
                if isinstance(slot.text, Long) is not wanted:
                    continue
                if slot.key is None:
                    self._cut_element(slot)
                else:
                    before = len(self.uncursored)
                    slot.members = self.cut(slot.key, slot.text)
                    if len(self.uncursored) > before:
                        self.uncursored[-1] = slot.path
        return self._fill(skeleton)[0]

    def _collect(self, node: Any, slots: list[_Slot], path: str) -> Any:
        if isinstance(node, Composed | _Fitted):
            # Sized within a budget of its own, and charged first.
            return node
        if isinstance(node, dict):
            out: dict[Any, Any] = {}
            for key, value in node.items():
                at = f"{path}/{key}" if path else str(key)
                if isinstance(value, str):
                    slot = _Slot(value, str(key), at)
                    slots.append(slot)
                    out[key] = slot
                else:
                    out[key] = self._collect(value, slots, at)
            return out
        if isinstance(node, list | tuple):
            items: list[Any] = []
            for value in node:
                at = f"{path}/*" if path else "*"
                if isinstance(value, str):
                    slot = _Slot(value, None, at)
                    slots.append(slot)
                    items.append(slot)
                else:
                    items.append(self._collect(value, slots, at))
            return items
        if isinstance(node, str):
            slot = _Slot(node, None, "(answer)")
            slots.append(slot)
            return slot
        return node

    def _fill(self, node: Any) -> tuple[Any, bool]:
        """The skeleton with each string as decided, and whether an element
        of a list in it was cut, for the object above to declare."""
        if isinstance(node, _Slot):
            members = node.members or {}
            return (members[""] if node.key is None else members), node.cut
        if isinstance(node, Composed | _Fitted):
            return node, False
        if isinstance(node, dict):
            out: dict[Any, Any] = {}
            for key, value in node.items():
                if isinstance(value, _Slot) and value.key is not None:
                    out.update(value.members or {})
                    continue
                filled, cut = self._fill(value)
                out[key] = filled
                if cut:
                    out[f"{key}_truncated"] = True
            return out, False
        if isinstance(node, list):
            items, any_cut = [], False
            for value in node:
                filled, cut = self._fill(value)
                items.append(filled)
                any_cut = any_cut or cut
            return items, any_cut
        return node, False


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


def _rows_in(node: Any, path: row_pages.Path = ()) -> list[tuple[row_pages.Path, Rows]]:
    """The :class:`Rows` of an answer, each under a key, with where it is."""
    if isinstance(node, Rows):
        return [(path, node)]
    if isinstance(node, Composed):
        return []
    if isinstance(node, dict):
        return [f for k, v in node.items() for f in _rows_in(v, (*path, k))]
    if isinstance(node, list):
        return [f for i, v in enumerate(node) for f in _rows_in(v, (*path, i))]
    return []


def _at(node: Any, path: row_pages.Path) -> Any:
    for step in path:
        node = node[step]
    return node


def _longs(node: Any) -> list[Long]:
    """The texts of an answer that can be read on."""
    if isinstance(node, Long):
        return [node]
    if isinstance(node, Composed):
        return []
    if isinstance(node, dict):
        return [t for v in node.values() for t in _longs(v)]
    if isinstance(node, list):
        return [t for v in node for t in _longs(v)]
    return []


def _wanted(text: Long) -> int:
    """What ``text`` would take of the budget, up to its ``cap``."""
    size = text_window.wire_bytes(text[text.start :])
    return size if text.cap is None else min(size, text.cap)


def _fit_rows(result: Any) -> Any:
    """``result`` with each :class:`Rows` in it as the rows that fit. They
    have the budget the rest of the answer leaves, of which the texts that can
    be read on keep half at most: such a text loses nothing by a shorter
    window, and a row left out costs another call. ``ROWS_FLOOR_BYTES`` more,
    out of the envelope, whatever the rest took: rows are measured whole, keys
    and ids included, which the budget leaves to the envelope."""
    found = _rows_in(result)
    if not found:
        return result
    longs = _longs(result)
    beside = text_window.wire_size(result) - sum(
        text_window.wire_size(part) for part in (*(r for _, r in found), *longs)
    )
    texts = min(sum(_wanted(t) for t in longs), READ_BUDGET_BYTES // 2)
    room = READ_BUDGET_BYTES - beside - texts
    room = max(room, 0) + row_pages.ROWS_FLOOR_BYTES
    shares = text_window.shares([text_window.wire_size(r) for _, r in found], room)
    out = result
    for (path, rows), share in zip(found, shares, strict=True):
        kept, said = rows.fitted(share)
        if said and (needs := scope_gate.needs([rows.ask])):
            said["needs"] = list(needs)
        out = row_pages.put(out, path, _Fitted(kept), said)
    return out


def _spent(result: Any) -> tuple[Any, _Budget]:
    """``result`` with its strings spent from one budget, and that budget."""
    budget = _Budget(max(_FLOOR_BYTES, READ_BUDGET_BYTES - _composed_bytes(result)))
    return budget.spend(result), budget


def _opaque(node: Any) -> bool:
    """A part no list of which is cut: sized already, or by its composer."""
    return isinstance(node, _Fitted) or (
        isinstance(node, Composed) and node.declared_bytes is not None
    )


def _too_long(out: Any, budget: _Budget, call: row_pages.Call) -> bool:
    """Whether fewer rows would serve the answer ``out`` better: it is past
    its envelope, or a text inside a list was cut with nothing to read it on,
    which a page of fewer rows gives whole, where the other rows can be asked
    for."""
    if call.resumable and any("*" in where.split("/") for where in budget.uncursored):
        return True
    return text_window.wire_size(out) > READ_BUDGET_BYTES + ANSWER_ENVELOPE_BYTES


#: How deep in one another the lists of an answer are cut: a list, the lists
#: of one row of it too large for a page, and so on. No answer nests deeper.
_DEPTH = 4


def _cut_rows(
    result: Any, out: Any, budget: _Budget, call: row_pages.Call
) -> tuple[Any, _Budget, dict[row_pages.Path, int]]:
    """``result`` with its lists cut to the rows that fit, spent again, and
    how many rows each cut list kept. The outermost lists first, sharing the
    room fairly; the lists inside a row only when the rows left are still too
    long, which is when one row alone is."""
    keep: dict[row_pages.Path, int] = {}
    for depth in range(_DEPTH):
        view = row_pages.cut_to(result, keep)
        lists = dict(row_pages.lists_at(view, depth, opaque=_opaque))
        if not lists:
            continue
        emptied = row_pages.cut_to(view, dict.fromkeys(lists, 0))
        room = READ_BUDGET_BYTES - text_window.wire_size(_spent(emptied)[0])
        cut = row_pages.allotted(lists, room)
        if not cut:
            continue
        keep |= cut
        out, budget = _spent(row_pages.cut_to(result, keep))
        if not _too_long(out, budget, call):
            break
    return out, budget, keep


def _declare(
    out: Any,
    whole: Any,
    keep: Mapping[row_pages.Path, int],
    shown: Any,
    call: row_pages.Call,
) -> Any:
    """``out`` with each cut list of ``keep`` said cut beside itself: its key
    ``K`` with ``K_truncated``, ``K_total`` and ``K_cursor``, or the
    ``next_cursor`` and ``truncated`` of a page where the list is one.
    ``shown`` is the answer before the cut and ``whole`` the read's whole one,
    which a cursor addresses."""
    main = _main_list(shown, call)
    ask = call.ask(whole)
    needs = list(scope_gate.needs([ask or ""])) or None
    for path, n in sorted(keep.items(), key=lambda k: -len(k[0])):
        total = len(_at(shown, path))
        cursor = None
        if call.resumable:
            address, before = _address(path, call)
            cursor = call.cursor(whole, address, before + n)
            total += before
        if path == ():
            out = {"items": out, "next_cursor": cursor, "truncated": True, "total": total}
            if ask is not None:
                out["ask"] = ask
                if needs is not None:
                    out["needs"] = needs
            continue
        said: dict[str, Any] = {
            "truncated": True,
            "total": total,
            "cursor": cursor,
            "ask": ask,
            "needs": needs,
        }
        if path == main and cursor is not None:
            _at(out, path[:-1]).update({"next_cursor": cursor, "truncated": True})
        elif isinstance(path[-1], str):
            holder = _at(out, path[:-1])
            holder.update({f"{path[-1]}_{k}": v for k, v in said.items() if v is not None})
    return out


def _main_list(shown: Any, call: row_pages.Call) -> row_pages.Path | None:
    """Where the list is that the answer is a page of, when it is one: the
    ``items`` of a tool with pages of its own, or its one list beside a
    ``truncated``. Its cut goes on by ``next_cursor``, the cursor its readers
    follow. Without either the tool's own cursor is a text's
    (``get_note_part``), and a list says its cut under its own key."""
    if not isinstance(shown, dict):
        return None
    lists = [k for k, v in shown.items() if isinstance(v, list)]
    paged = call.own or (call.resume is not None and call.resume.path == ())
    if not paged or not lists:
        return None
    if "items" in lists:
        return ("items",)
    return (lists[0],) if len(lists) == 1 and "truncated" in shown else None


def _address(path: row_pages.Path, call: row_pages.Call) -> tuple[row_pages.Path, int]:
    """Where the list at ``path`` of the answer is in the read's whole answer,
    and how many of its rows came before the first here: the same place, but
    for an answer that goes on with one list, given under its key alone."""
    at = call.resume
    if at is None:
        return path, 0
    if len(path) == 1:
        return at.path, at.given
    return (*at.path, at.given + int(path[1]), *path[2:]), 0


def _resumed(result: Any, at: row_pages.Resume, call: row_pages.Call) -> dict[str, Any]:
    """The answer that goes on with the list ``at`` names: its next rows under
    its own key, and nothing else of the answer, which the first gave, but the
    tool's own way to its next page."""
    rows = row_pages.rest(result, at)
    if at.path == ():
        return {"items": rows, "next_cursor": None, "truncated": False}
    key = next((s for s in reversed(at.path) if isinstance(s, str)), "items")
    page = {key: rows}
    if call.own and len(at.path) == 1 and _main_list(result, call) == at.path:
        page |= {k: result[k] for k in ("next_cursor", "truncated") if k in result}
    return page


def render(result: Any, *, tool: str | None = None, call: row_pages.Call | None = None) -> Any:
    """``result`` with every string in it spent from one shared budget and
    every cut declared (:meth:`_Budget.spend`), and, when that leaves it too
    long, its lists cut to the rows that fit (:func:`_cut_rows`). ``call`` is
    the call that made it: whether the tool only reads, so that a list cut can
    be read on by calling it again, and the list this call goes on with.

    What nothing reads on is logged as a warning naming ``tool`` and where it
    stood: a text cut with no cursor, and a list cut in the answer of a tool
    that writes. So is an answer still past ``READ_BUDGET_BYTES`` and
    :data:`ANSWER_ENVELOPE_BYTES`, with its size, and a composed part past
    its own budget."""
    call = call or row_pages.Call(tool=tool)
    if isinstance(result, row_pages.Page):
        result = result.shown(call)
    for size, declared in _composed_past(result):
        _log.warning(
            "read budget: %s composed a part of %d bytes, past the %d it declares",
            tool,
            size,
            declared,
            extra={"read_budget_tool": tool, "read_budget_composed_over": (size, declared)},
        )
    shown = result if call.resume is None else _resumed(result, call.resume, call)
    shown = _fit_rows(shown)
    out, budget = _spent(shown)
    lost: list[str] = []
    if _too_long(out, budget, call):
        out, budget, keep = _cut_rows(shown, out, budget, call)
        if keep:
            out = _declare(out, result, keep, shown, call)
        if not call.resumable and call.ask(result) is None:
            lost = ["/".join("*" if isinstance(s, int) else s for s in p) or "*" for p in keep]
    if budget.uncursored or lost:
        _log.warning(
            "read budget: %s cut %s with no cursor",
            tool,
            ", ".join([*budget.uncursored, *lost]),
            extra={
                "read_budget_tool": tool,
                "read_budget_uncursored": (*budget.uncursored, *lost),
            },
        )
    size = text_window.wire_size(out)
    if size > READ_BUDGET_BYTES + ANSWER_ENVELOPE_BYTES:
        _log.warning(
            "read budget: %s answered %d bytes, past the budget and its envelope",
            tool,
            size,
            extra={"read_budget_tool": tool, "read_budget_over": size},
        )
    return out


def report(data: dict[str, Any], *, offset: int = 0) -> dict[str, Any]:
    """A problem report from ``offset`` characters into its body and
    messages. A text already given whole is left out; when the budget ends
    first, ``next_offset`` is where to go on and ``messages_left`` how many
    messages were not reached at all. Composed within its own budget, so the
    answer's renders it as it is."""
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
        budget.left -= w.wire_bytes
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
    return Composed(data)


def reports(data: dict[str, Any]) -> dict[str, Any]:
    """A reporter's list: each body from its start, whole in ``report_read``."""
    budget = _Budget()
    for row in data["reports"]:
        budget.text(row, "body")
    return Composed(data)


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


#: What one parameter of a refusal takes at most. A refusal says it twice, in
#: its sentence and among its ``params``.
REFUSAL_PARAM_BYTES = 4_000


def shorten(refusal: DomainError) -> None:
    """A refusal is an answer too, and one of its parameters can name rows:
    ``task.held_back`` lists every wait that holds a task, 37 bytes each and
    twice, so 1,000 waits made a refused start 74,434 bytes. The first ones
    are kept, whole, with how many bytes there were; the sentence names where
    the rest is, as it does for any of them (``held_back_by`` of the task).

    Cut here, for every tool on both surfaces, and not where the refusal is
    raised: REST and the web read the same parameters whole."""
    if all(text_window.wire_size(v) <= REFUSAL_PARAM_BYTES for v in _plain(refusal).values()):
        return
    for key, value in _plain(refusal).items():
        size = text_window.wire_size(value)
        if size <= REFUSAL_PARAM_BYTES:
            continue
        said = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        head = text_window.window(said, budget=REFUSAL_PARAM_BYTES).text
        # Not inside an id or a word, when there is a place to stop at.
        stop = max(head.rfind(","), head.rfind(" "))
        refusal.params[key] = f"{head[:stop] if stop > 0 else head} ... ({size} bytes in all)"
    refusal.args = (render_sentence(refusal.wording, DEFAULT_LOCALE, **refusal.params),)


def _plain(refusal: DomainError) -> dict[str, Any]:
    return jsonable_params(refusal.params)


def budgeted(fn: Callable[..., Any], *, name: str | None = None) -> Callable[..., Any]:
    """``fn`` with its answer rendered, as the tool ``name`` (its function's
    name by default) for the warnings the render logs, and with the cursor of
    a list a former answer cut taken out of its arguments (``row_pages``).
    Sync stays sync: FastMCP decided how to call the tool when it was added,
    from the function it was given."""
    if getattr(fn, "__budgeted__", False):
        return fn
    name = name or getattr(fn, "__name__", None)
    if inspect.iscoroutinefunction(fn):

        async def run_async(*args: Any, **kwargs: Any) -> Any:
            call, args, kwargs = row_pages.bind(fn, name, args, kwargs)
            try:
                answer = await fn(*args, **kwargs)
            except DomainError as refusal:
                shorten(refusal)
                raise
            return render(answer, tool=name, call=call)

        wrapped: Callable[..., Any] = functools.wraps(fn)(run_async)
    else:

        def run_sync(*args: Any, **kwargs: Any) -> Any:
            call, args, kwargs = row_pages.bind(fn, name, args, kwargs)
            try:
                answer = fn(*args, **kwargs)
            except DomainError as refusal:
                shorten(refusal)
                raise
            return render(answer, tool=name, call=call)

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
    the same row, of the id that addresses it for ``kind`` (several keys,
    joined by ``/``, when one id does not name it alone); a row where that
    key is empty is not this kind of text and is left for another mark; a
    key with dots names one inside an object of the row.
    ``digest`` is the key of the row's SHA-256 of it, if any.

    ``anchor`` is for a text that is one field among several of a row the
    id names (a handoff's sections, an escalation's question): the id is
    read from the object ``anchor`` steps down the path, and the address
    goes on with the rest of the path to the text, each list position by
    its index, which is where ``read_text`` finds it again
    (:func:`in_snapshot`). ``field`` replaces that rest of the path where
    the answer nests the text under names of its own (a comment's quote in
    the person's day)."""

    path: tuple[str, ...]
    kind: TextKind | None = None
    ref: str | tuple[str, ...] | None = None
    digest: str | None = None
    cursor_key: str | None = None
    anchor: int | None = None
    field: str | None = None


def mark(data: Any, marks: Sequence[Mark]) -> Any:
    """Wrap the texts ``marks`` name in :class:`Long`, in place."""
    for m in marks:
        _mark(data, m, m.path, data, ())
    return data


def _ref(row: Any, keys: str | tuple[str, ...]) -> str | None:
    """The id at ``keys`` of ``row``, or None when any of it is empty. A key
    with dots goes down the objects it names (``escalation.decision_id``)."""
    values = []
    for key in (keys,) if isinstance(keys, str) else keys:
        value = row
        for step in key.split("."):
            value = value.get(step) if isinstance(value, dict) else None
        values.append(value)
    return "/".join(str(v) for v in values) if all(values) else None


def _mark(node: Any, m: Mark, path: tuple[str, ...], anchor: Any, trail: tuple[str, ...]) -> None:
    if m.anchor is not None and len(trail) == m.anchor:
        anchor = node
    head, rest = path[0], path[1:]
    if head == "*":
        if isinstance(node, list):
            for i, item in enumerate(node):
                _mark(item, m, rest, anchor, (*trail, str(i)))
        return
    if not isinstance(node, dict):
        return
    if rest:
        _mark(node.get(head), m, rest, anchor, (*trail, head))
        return
    text = node.get(head)
    if not isinstance(text, str) or isinstance(text, Long):
        return
    ref: str | None = None
    if m.ref is not None:
        ref = _ref(node if m.anchor is None else anchor, m.ref)
        if ref is None:
            return
        if m.field is not None:
            ref = f"{ref}/{m.field}"
        elif m.anchor is not None:
            ref = "/".join((ref, *trail[m.anchor :], head))
    node[head] = Long(
        text,
        kind=m.kind,
        ref=ref,
        digest=node.get(m.digest) if m.digest is not None else None,
        cursor_key=m.cursor_key,
    )


__all__ = [
    "READ_BUDGET_BYTES",
    "Composed",
    "Long",
    "Mark",
    "Rows",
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
