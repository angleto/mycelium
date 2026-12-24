"""The rows of an MCP answer held to the read budget, for every tool at once.

``read_budget`` cuts every string of an answer. That leaves an answer as long
as its rows: a task held back by 300 others answered ``get_task`` with 67,199
bytes, 100 handoffs made ``task_handoffs_list`` 153,891 and 300 checklist
items ``list_checklist`` 58,581 (task 0fa73a5c, fifth check), and each of the
four checks before had found another list nobody had bounded. A cut written in
each tool is bounded only where somebody thought of it, so the rows are cut
where the strings are: in the render of every answer, whatever the tool and
whatever the list is called.

**What a cut list says.** A list ``K`` that does not fit keeps its first rows,
whole, and says beside itself ``K_truncated``, ``K_total`` (how many rows it
has) and, on a tool that only reads, ``K_cursor``: the same call with that as
its ``cursor`` answers the list from the next row, and so on until no cursor
comes. A tool with pages of its own says it with the ``next_cursor`` its
readers already follow, and once the rows of the page are all read the tool's
own ``next_cursor`` is in its place, so one loop reads everything. An answer
that is a bare list becomes ``{items, next_cursor, truncated, total}`` when,
and only when, it does not fit.

**The cursor** (:class:`Resume`) runs the same read again and goes on after
the rows it gave. It is bound to them, as a text's cursor is to its text: it
carries how many rows were given and a digest of which ones, and if the list
no longer begins with those rows (one inserted, removed or moved among them)
it is ``concurrency.stale_version``: read again from the start. So a row is
never skipped without the reader being told, whatever the list is ordered by,
an order a write can move included, which a keyset cannot promise. It carries
a digest of the arguments too: with others it is refused.

**Only a read is run again.** Running ``task_pull`` again takes another task,
so an answer of a tool that writes has no such cursor. Its tool names the read
that has its lists whole (:func:`read_by`), and a list it cuts says that call
as ``K_ask``. A list worth more than a cut is wrapped in :class:`Rows`, which
can also write its rows in brief. A tool that names no read has its lists cut
and declared all the same, so that the answer reaches a client which would
refuse it whole, and the cut is logged like a text cut with no cursor, which
fails the test in which it happened.

What it does not do. It bounds what is on the wire, not what the read costs:
each page runs the read whole, so a walk over n rows reads them once a page.
Lists long enough for that to matter page in their own query
(``text_window.page``). An object used as a map (keys that are data) is not a
list and is not cut: the render logs an answer it leaves too long.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import operator
import types
import typing
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, cast

from pydantic import BaseModel, Field

from mycelium_core import text_window
from mycelium_core.concurrency import raise_stale_version
from mycelium_core.operations.paging import decode_cursor, encode_cursor, invalid

CURSOR_ARG = "cursor"
CURSOR_DOC = "Goes on with a list this read cut: the cursor it gave, same arguments."

#: What a cursor of this module begins with: no tool's own cursor does (they
#: begin with a sort key or a kind of text).
_MARK = "~rows"
_DIGEST_CHARS = 16

#: What a list keeps however much the rest of the answer took: a few rows and
#: the way to the others. With a composed part of 24,000 bytes beside it, an
#: answer stays under the budget and its envelope.
ROWS_FLOOR_BYTES = 4_000
#: What the marks of one cut list cost at most: its cursor (a tool's name, its
#: own cursor inside, a path, two digests), its total and their keys.
_MARKS_BYTES = 600

Path = tuple[str | int, ...]


class Rows(list[Any]):
    """A list inside an answer whose rows grow with use, with the read that
    has all of them (``ask``, a call as a reader writes it). ``brief`` writes
    a row in fewer words: when the rows do not all fit in full and do in
    brief, all are named rather than some described, and ``K_brief`` says so.
    The render sizes it before the texts beside it."""

    def __init__(
        self,
        rows: Sequence[Any],
        *,
        ask: str,
        brief: Callable[[Any], Any] | None = None,
    ) -> None:
        super().__init__(rows)
        self.ask = ask
        self.brief = brief

    def fitted(self, room: int) -> tuple[list[Any], dict[str, Any]]:
        """The rows ``room`` bytes hold, and what to say beside them, under
        the list's key."""
        if text_window.wire_size(self) <= room:
            return list(self), {}
        rows: list[Any] = list(self)
        said: dict[str, Any] = {"ask": self.ask}
        if self.brief is not None:
            rows = [self.brief(r) for r in rows]
            said = {"brief": True, **said}
        n = _that_fit(rows, room)
        if n < len(rows):
            said = {"truncated": True, "total": len(rows), **said}
        return rows[:n], said


class Page(list[Any]):
    """The rows of a page of a tool that answers a bare list, with the
    ``next_cursor`` of its next page: the list as it is when there is no
    other, and ``{items, next_cursor, truncated}`` when there is, so a list
    its tool ends at a count says so and gives the way on."""

    def __init__(self, rows: Sequence[Any], next_cursor: str | None) -> None:
        super().__init__(rows)
        self.next_cursor = next_cursor

    def shown(self, call: Call) -> Any:
        """The answer: every page of a walk has the shape of its first."""
        if self.next_cursor is None and call.own_cursor is None:
            return list(self)
        return {
            "items": list(self),
            "next_cursor": self.next_cursor,
            "truncated": self.next_cursor is not None,
        }


@dataclass(frozen=True)
class Resume:
    """Where a list goes on: the ``path`` of the list in the read's answer,
    how many of its rows were ``given`` and a ``digest`` of which."""

    path: Path
    given: int
    digest: str


@dataclass(frozen=True)
class Call:
    """One call of a tool, as far as its lists are concerned. ``resumable``:
    the tool only reads and takes a cursor, so a list can go on. ``own``: the
    tool has pages of its own, and ``own_cursor`` is the one it was asked
    for. ``read_by``: for a tool that writes, the call that reads what it
    answered."""

    tool: str | None = None
    resumable: bool = False
    own: bool = False
    own_cursor: str | None = None
    arguments: str = ""
    resume: Resume | None = None
    read_by: Callable[[Any], str] | None = None

    def ask(self, whole: Any) -> str | None:
        """The call that has whole the lists of ``whole``, the answer of a
        tool that writes, when it named one (:func:`read_by`)."""
        return None if self.read_by is None else self.read_by(whole)

    def cursor(self, whole: Any, path: Path, given: int) -> str:
        """The cursor that goes on with the list at ``path`` of ``whole``
        after its first ``given`` rows."""
        digest = _digest(whole, path, given)
        return encode_cursor(
            [_MARK, self.tool, self.own_cursor, self.arguments, list(path), given, digest]
        )


NO_CALL = Call()


def read_by[F: Callable[..., Any]](call: str) -> Callable[[F], F]:
    """Declares, on a tool that writes, the read that has the lists of its
    answer whole: ``call`` as a reader writes it, with the tool's arguments
    and its answer's own fields in braces (``{task_id}``, ``{task[id]}``). A
    list the answer has to cut says that call beside it, as ``K_ask``."""

    def declare(fn: F) -> F:
        cast(Any, fn).__read_by__ = call
        return fn

    return declare


def _named_read(
    fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Callable[[Any], str] | None:
    call = getattr(fn, "__read_by__", None)
    if call is None:
        return None
    try:
        given = dict(inspect.signature(fn).bind_partial(*args, **kwargs).arguments)
    except TypeError:
        given = {}
    return lambda whole: call.format_map({**given, **(whole if isinstance(whole, dict) else {})})


def _arguments_digest(arguments: Mapping[str, Any]) -> str:
    said = {k: v for k, v in arguments.items() if k not in ("token", "org_id", CURSOR_ARG)}
    raw = json.dumps(said, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:_DIGEST_CHARS]


def bind(
    fn: Callable[..., Any], tool: str | None, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[Call, tuple[Any, ...], dict[str, Any]]:
    """The call ``fn(*args, **kwargs)`` as a :class:`Call`, and the arguments
    to run the tool with: a cursor of this module taken out and the tool's own
    put back. A call that does not bind is left to ``fn`` to refuse."""
    declared = getattr(fn, "__rows_cursor__", None)
    if declared is None:
        return Call(tool=tool, read_by=_named_read(fn, args, kwargs)), args, kwargs
    signature = inspect.signature(fn)
    try:
        bound = signature.bind(*args, **kwargs)
    except TypeError:
        return Call(tool=tool), args, kwargs
    bound.apply_defaults()
    arguments = _arguments_digest(bound.arguments)
    asked = bound.arguments.get(CURSOR_ARG)
    own = declared == "own"
    resume = None
    if isinstance(asked, str) and asked:
        resume, own_cursor = _resume(asked, tool, arguments)
        if resume is not None:
            asked = own_cursor
        elif not own:
            raise invalid(str(tool), "cursor: not one this read issued")
    run = dict(bound.arguments)
    if own:
        run[CURSOR_ARG] = asked
    else:
        run.pop(CURSOR_ARG, None)
    call = Call(
        tool=tool,
        resumable=True,
        own=own,
        own_cursor=asked if own and asked else None,
        arguments=arguments,
        resume=resume,
    )
    return call, (), run


def _resume(token: str, tool: str | None, arguments: str) -> tuple[Resume | None, str | None]:
    """The place a cursor of this module names, and the tool's own cursor it
    was given under; ``(None, None)`` for any other cursor, which is the
    tool's to read."""
    try:
        raw = decode_cursor(token)
    except ValueError:
        return None, None
    if not raw or raw[0] != _MARK:
        return None, None
    match raw:
        case [_, str() as name, own, str() as of, list() as path, int() as given, str() as digest]:
            if (
                name != tool
                or of != arguments
                or not (own is None or isinstance(own, str))
                or given < 1
                or not all(isinstance(p, str | int) for p in path)
            ):
                raise invalid(str(tool), "cursor: not one this read issued with these arguments")
            return Resume(tuple(path), given, digest), own
        case _:
            raise invalid(str(tool), "cursor: not one this read issued")


# --------------------------------------------------------------------------
# Which rows were given
# --------------------------------------------------------------------------


def _id_key(rows: Sequence[Any]) -> str | None:
    """The key that names a row of ``rows``: ``id``, or the row's first key
    when it ends in ``_id`` and no two rows share it. None when there is none,
    and a row is then the whole of what it says."""
    if not rows or not all(isinstance(r, dict) and r for r in rows):
        return None
    if all("id" in r for r in rows):
        return "id"
    first = str(next(iter(rows[0])))
    if first.endswith("_id") and all(first in r for r in rows):
        return first if len({str(r[first]) for r in rows}) == len(rows) else None
    return None


def _digest(whole: Any, path: Path, given: int) -> str:
    """A digest of the first ``given`` rows of the list at ``path`` and of the
    rows it stands inside, by what names each: a field that changes on a row
    already given (when a session was last seen) does not make its list
    another list."""
    seen = hashlib.sha256()

    def add(rows: Sequence[Any], chosen: Sequence[Any]) -> None:
        key = _id_key(rows)
        for row in chosen:
            named = row if key is None else row[key]
            seen.update(json.dumps(named, default=str, sort_keys=True).encode("utf-8", "replace"))
            seen.update(b"\n")

    node = whole
    for step in path:
        if isinstance(step, int):
            add([node[step]], [node[step]])
        node = node[step]
    add(node[:given], node[:given])
    return seen.hexdigest()[:_DIGEST_CHARS]


def rest(whole: Any, resume: Resume) -> list[Any]:
    """The rows of the list ``resume`` names after the ones given, or
    ``concurrency.stale_version`` when the list no longer begins with them."""
    node = whole
    for step in resume.path:
        if isinstance(node, dict) and step in node:
            node = node[step]
        elif isinstance(node, list) and isinstance(step, int) and 0 <= step < len(node):
            node = node[step]
        else:
            raise_stale_version(None)
    if not isinstance(node, list) or len(node) < resume.given:
        raise_stale_version(None)
    if _digest(whole, resume.path, resume.given) != resume.digest:
        raise_stale_version(None)
    return node[resume.given :]


# --------------------------------------------------------------------------
# Which rows fit
# --------------------------------------------------------------------------


def _that_fit(rows: Sequence[Any], room: int) -> int:
    """How many of ``rows``, from the first, ``room`` bytes hold, each
    measured whole as it is written; one at least."""
    # The brackets, less the comma the first row has not.
    spent = 1
    for n, row in enumerate(rows):
        spent += text_window.wire_size(row) + 1
        if spent > room:
            return max(n, 1)
    return len(rows)


def lists_at(node: Any, depth: int, *, opaque: Callable[[Any], bool]) -> Iterator[tuple[Path, Any]]:
    """The lists of ``node`` standing inside ``depth`` others, with where
    each is. ``opaque`` parts are not looked into, and a list that is itself
    an element of one is part of its row: nothing beside it could say it was
    cut."""

    def walk(node: Any, path: Path, inside: int) -> Iterator[tuple[Path, Any]]:
        if opaque(node):
            return
        if isinstance(node, dict):
            for key, value in node.items():
                yield from walk(value, (*path, key), inside)
        elif isinstance(node, list):
            if path and isinstance(path[-1], int):
                return
            if inside == depth:
                yield path, node
                return
            for i, value in enumerate(node):
                yield from walk(value, (*path, i), inside + 1)

    yield from walk(node, (), 0)


def allotted(lists: Mapping[Path, list[Any]], room: int) -> dict[Path, int]:
    """How many rows each of ``lists`` keeps of ``room`` bytes, for the ones
    that lose some: a list that fits its fair share is whole and the others
    split what is left, so a short list is never cut for a long one."""
    sizes = [text_window.wire_size(rows) + _MARKS_BYTES for rows in lists.values()]
    shares = text_window.shares(sizes, max(room, ROWS_FLOOR_BYTES))
    keep = {
        path: _that_fit(rows, share - _MARKS_BYTES)
        for (path, rows), share in zip(lists.items(), shares, strict=True)
    }
    return {path: n for path, n in keep.items() if n < len(lists[path])}


def cut_to(node: Any, keep: Mapping[Path, int]) -> Any:
    """``node`` with only the first rows of each list in ``keep``, copied down
    to them and shared elsewhere."""
    for path, n in keep.items():
        node = _replaced(node, path, operator.itemgetter(slice(n)))
    return node


def put(node: Any, path: Path, value: Any, said: Mapping[str, Any]) -> Any:
    """``node`` with ``value`` at ``path``, whose last step is a key ``K`` of
    an object, and what is ``said`` of it beside it, each under ``K_<name>``."""
    key = path[-1]

    def change(holder: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in holder.items():
            if k != key:
                out[k] = v
                continue
            out[k] = value
            out |= {f"{k}_{name}": what for name, what in said.items()}
        return out

    return _replaced(node, path[:-1], change)


def _replaced(node: Any, path: Path, change: Callable[[Any], Any]) -> Any:
    if not path:
        return change(node)
    step, below = path[0], path[1:]
    copy = node.like(dict(node)) if hasattr(node, "like") else node.copy()
    copy[step] = _replaced(node[step], below, change)
    return copy


# --------------------------------------------------------------------------
# The argument a read takes
# --------------------------------------------------------------------------


def _holds_a_list(tp: Any, seen: frozenset[Any] = frozenset()) -> bool:
    """Whether an answer of type ``tp`` can carry a list: a model is read by
    its fields, and what says nothing (``Any``, a bare ``dict``) can."""
    if tp is Any or tp is inspect.Signature.empty or tp in (dict, list, tuple, object):
        return True
    if tp in seen:
        return False
    origin = typing.get_origin(tp)
    if origin in (list, tuple, set, frozenset):
        return True
    if origin is Annotated:
        return _holds_a_list(typing.get_args(tp)[0], seen)
    if origin is dict or origin in (typing.Union, types.UnionType):
        return any(_holds_a_list(a, seen) for a in typing.get_args(tp))
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return any(_holds_a_list(f.annotation, seen | {tp}) for f in tp.model_fields.values())
    return False


def with_cursor(fn: Callable[..., Any], *, answer: Any = None) -> Callable[..., Any]:
    """``fn``, the function of a tool that only reads, declaring the
    ``cursor`` its cut lists go on by (:func:`bind` takes it out of the call):
    the tool's own argument where it has one, one added to its signature
    where it has none and its answer (``answer``, or what it is annotated to
    return) can carry a list. A list answer is annotated as the page it may
    become, so a transport that checks an answer against its type takes
    both."""
    signature = inspect.signature(fn, eval_str=True)
    marked = cast(Any, fn)
    if CURSOR_ARG in signature.parameters:
        marked.__rows_cursor__ = "own"
        return fn
    returns = signature.return_annotation
    if not _holds_a_list(returns if answer is None else answer):
        return fn
    params = list(signature.parameters.values())
    at = len(params)
    if params and params[-1].kind is inspect.Parameter.VAR_KEYWORD:
        at -= 1
    params.insert(
        at,
        inspect.Parameter(
            CURSOR_ARG,
            inspect.Parameter.KEYWORD_ONLY,
            # A plain string, as ``worker_id`` is: the optional form publishes
            # a null branch on every read tool.
            default="",
            annotation=Annotated[str, Field(description=CURSOR_DOC)],
        ),
    )
    if typing.get_origin(returns) is list:
        returns = returns | dict[str, Any]

    if inspect.iscoroutinefunction(fn):

        async def run_async(*args: Any, **kwargs: Any) -> Any:
            kwargs.pop(CURSOR_ARG, None)
            return await fn(*args, **kwargs)

        run: Any = run_async
    else:

        def run_sync(*args: Any, **kwargs: Any) -> Any:
            kwargs.pop(CURSOR_ARG, None)
            return fn(*args, **kwargs)

        run = run_sync
    run.__name__ = getattr(fn, "__name__", "tool")
    run.__qualname__ = getattr(fn, "__qualname__", run.__name__)
    run.__module__ = fn.__module__
    run.__doc__ = fn.__doc__
    run.__wrapped__ = fn
    run.__signature__ = signature.replace(parameters=params, return_annotation=returns)
    run.__annotations__ = {p.name: p.annotation for p in params} | {"return": returns}
    run.__rows_cursor__ = "added"
    return cast(Callable[..., Any], run)


__all__ = [
    "CURSOR_ARG",
    "CURSOR_DOC",
    "NO_CALL",
    "ROWS_FLOOR_BYTES",
    "Call",
    "Page",
    "Path",
    "Resume",
    "Rows",
    "allotted",
    "bind",
    "cut_to",
    "lists_at",
    "put",
    "read_by",
    "rest",
    "with_cursor",
]
