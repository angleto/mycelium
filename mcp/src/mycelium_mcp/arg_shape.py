"""One rule for the arguments of a call, on every MCP level: a key the tool does
not publish is refused by name, never dropped, and a value of another type than
the one published is refused with the type the key takes.

Why this exists (task 675955a7). Both MCP servers here are FastMCP, and a
FastMCP argument model ignores a key it does not declare. ``execute_tool`` has
two levels, its own (``name``, ``arguments``) and the concrete tool's inside
``arguments``, and only the inner one refused unknown keys, by accident of
calling the function directly. A filter written one level too high,
``execute_tool(name='count_tasks', q='...')``, was dropped by the outer model:
the tool ran unfiltered and returned the organisation's total as if it were
the filtered answer. A read returned more than asked; a write could act on
something other than what was named. The registry surface, which serves every
concrete tool directly, dropped extra keys the same way.

So the rule lives here, once:

- :func:`closed_schema` puts ``additionalProperties: false`` on every schema a
  server publishes, so a client reading the schema is told the truth;
- :func:`argument_error` is the check, against the same property set
  the schema publishes, so the two cannot disagree (parity is tested over
  every tool);
- :func:`read_values` reads the values with the model that schema was generated
  from (task a868ed13). The gateway runs a tool's function without going
  through FastMCP, so nothing compared a value with its type: a list given for
  an id was answered ``'list' object has no attribute 'replace'``, and the
  registry surface answered the same mistake in FastMCP's own words;
- :class:`ClosedArgsFastMCP` applies both to everything a FastMCP server
  registers and calls; the gateway reuses the function for the inner level,
  which it dispatches without going through FastMCP.

The refusal is written for a model to correct itself in one step: which key,
where it belonged, and the call in the right shape with the caller's own
values. The example is held to the same check as the call, so what it shows is
not refused in turn: a value the right key does not take is shown unwrapped or
wrapped when that is all it needs (``tag_ids=['x']`` for ``tag_id='x'``), and
otherwise there is no example. Nothing is folded or moved silently -- a
case-insensitive match or a key lifted into ``arguments`` would be a second,
unpublished calling convention -- the refusal only suggests.

Only top-level keys are checked. A key inside a parameter whose value is itself
an object is validated by the tool (or by its argument model) as before. A bound
or a format is refused here too, except for a tool bound to a registry operation
when the gateway runs it: ``Operation.parse`` refuses those, with the code REST
gives (``types_only``).
"""

from __future__ import annotations

import difflib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools.base import Tool
from mcp.server.fastmcp.utilities.func_metadata import FuncMetadata
from mcp.types import Tool as MCPTool
from pydantic import ValidationError

from mycelium_core.storable_text import text_fault
from mycelium_mcp.unexpected import shielded

#: The code every argument-shape refusal carries, on both levels and both
#: transports. It is the one ``execute_tool`` already returned for a missing
#: or mistyped argument, so a client has one code to branch on.
INVALID_ARGUMENTS = "invalid_arguments"

#: What pydantic calls a value of another type, beside every code that ends in
#: ``_type``. A closed set is a type, so a value outside it is one of these
#: (``enum``, ``literal_error``; task c550cf47). The other refusals of a model (a
#: bound, a format, a key inside an object) are not about the type.
_TYPE_ERRORS = frozenset(
    {
        "bool_parsing",
        "enum",
        "float_parsing",
        "int_from_float",
        "int_parsing",
        "literal_error",
        "none_required",
    }
)

#: How long a caller's own value may be before the example abbreviates it. The
#: example is there to show a shape, and a pasted note body would bury it.
_EXAMPLE_VALUE_CHARS = 60


def closed_schema(schema: Mapping[str, Any] | None) -> dict[str, Any]:
    """A copy of an object input schema that says it takes nothing else."""
    out = dict(schema or {})
    out.setdefault("type", "object")
    out.setdefault("properties", {})
    out["additionalProperties"] = False
    return out


def _json_type(value: Any) -> str:
    """The JSON name of a value's type; a Python name for what is not JSON."""
    if value is None:
        return "null"
    names: tuple[tuple[type | tuple[type, ...], str], ...] = (
        (bool, "boolean"),
        (int, "integer"),
        (float, "number"),
        (str, "string"),
        ((list, tuple), "array"),
        (Mapping, "object"),
    )
    return next((name for t, name in names if isinstance(value, t)), type(value).__name__)


def _resolved(schema: Mapping[str, Any], root: Mapping[str, Any]) -> Mapping[str, Any]:
    """``schema``, or the definition it points at."""
    ref = schema.get("$ref")
    if not isinstance(ref, str):
        return schema
    found = root.get("$defs", {}).get(ref.rsplit("/", 1)[-1], {})
    return found if isinstance(found, Mapping) else {}


def _branches(schema: Mapping[str, Any], root: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The alternatives a published schema admits, itself when it has one."""
    schema = _resolved(schema, root)
    for union in ("anyOf", "oneOf", "allOf"):
        if union in schema:
            return [b for part in schema[union] for b in _branches(part, root)]
    return [schema]


def _admitted(schema: Mapping[str, Any], root: Mapping[str, Any]) -> frozenset[str] | None:
    """The JSON types a published schema admits, or None when it admits any."""
    out: set[str] = set()
    for branch in _branches(schema, root):
        declared = branch.get("type")
        if declared is None:
            values = branch.get("enum", [branch["const"]] if "const" in branch else None)
            if values is None:
                return None
            out |= {_json_type(v) for v in values}
        else:
            out |= {declared} if isinstance(declared, str) else set(declared)
    return frozenset(out)


def _type_words(schema: Mapping[str, Any], root: Mapping[str, Any]) -> str:
    """The type a published schema asks for, in the words of JSON Schema."""
    words: list[str] = []
    for branch in _branches(schema, root):
        declared = branch.get("type")
        if "enum" in branch or "const" in branch:
            values = branch.get("enum", [branch.get("const")])
            word = "one of " + ", ".join(repr(v) for v in values)
        elif declared == "array" and "items" in branch:
            word = f"array of {_type_words(branch['items'], root)}"
        elif isinstance(declared, str):
            word = f"{declared} ({branch['format']})" if "format" in branch else declared
        else:
            word = " or ".join(declared) if declared else "any value"
        if word not in words:
            words.append(word)
    return " or ".join(words)


@dataclass(frozen=True, slots=True)
class WrongValue:
    """A value its key does not take."""

    #: The type the key takes, and the JSON type written.
    expected: str
    given: str
    #: Whether the call may leave the key out, which is what a null written for
    #: a key that has a default but no null most likely meant.
    optional: bool
    #: What is wrong with a value of the right type, and where inside it: a
    #: number in an array of ids, a bound, a format.
    why: str | None = None
    at: str | None = None
    #: What the schema says of the key. A caller that never read it is refused
    #: with the way out in the refusal, not one call away: a note part sent to
    #: ``get_text_block_capability`` has a tool of its own, and "one of
    #: 'task_description', 'annotation'" does not name it (task c550cf47).
    about: str | None = None

    def sentence(self, key: str) -> str:
        if self.why is not None:
            place = f"at {self.at}, " if self.at is not None else ""
            return f"'{key}' takes {self.expected}: {place}{self.why}"
        omit = ": leave it out" if self.given == "null" and self.optional else ""
        return f"'{key}' takes {self.expected}, not {self.given}{omit}"

    def fields(self) -> dict[str, str]:
        about = {"about": self.about} if self.about is not None else {}
        if self.why is None:
            return {"expected": self.expected, "given": self.given, **about}
        place = {"at": self.at} if self.at is not None else {}
        return {"expected": self.expected, **place, "why": self.why, **about}


@dataclass(frozen=True, slots=True)
class Values:
    """What the values of a call are, read with the tool's argument model."""

    #: As written, a JSON text read as the array or object it holds.
    written: dict[str, Any]
    #: As the model reads them (``"5"`` is 5 for an integer), for the keys given;
    #: ``written`` when the model refuses one.
    read: dict[str, Any]
    wrong: Mapping[str, WrongValue]
    #: Required keys the call does not carry.
    missing: Sequence[str]
    #: Every key whose value the model refuses, those of ``wrong`` and those
    #: left for the tool to refuse.
    refused: frozenset[str]


class _Metadata(FuncMetadata):
    """FastMCP's reading of a call, but a text stays a text where one is asked.

    FastMCP reads the value of every parameter that is not exactly ``str`` as
    JSON when it can be, so for a ``str | None`` a description that happens to
    be a JSON object became that object and was refused."""

    takes_text: frozenset[str] = frozenset()

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        out = dict(data)
        for key, value in data.items():
            if not isinstance(value, str) or key in self.takes_text:
                continue
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                continue
            if parsed is None or isinstance(parsed, list | dict):
                out[key] = parsed
        return out


def read_values(
    tool: Tool,
    given: Mapping[str, Any],
    *,
    types_only: bool = False,
    for_another: str | None = None,
) -> Values:
    """The values of a call to ``tool``, and which of them it does not take.

    Read with the model FastMCP built from the tool's signature, the one its
    published schema was generated from, so the schema and this cannot
    disagree. A key the model does not have is not reported here.

    ``types_only`` is for a tool whose function parses its own arguments: a
    value of the right type outside a bound or a format is left to it. A string
    the database cannot hold is not: the tool would take it and fail inside.

    ``for_another`` names the parameter that holds another tool's arguments: the
    strings in it are left to the check of that tool, which knows its keys."""
    schema = tool.parameters or {}
    properties = schema.get("properties", {})
    written = tool.fn_metadata.pre_parse_json(dict(given))
    no_text = {
        key: WrongValue(
            expected=_type_words(properties.get(key, {}), schema),
            given=_json_type(value),
            optional=key not in schema.get("required", ()),
            why=fault.value,
        )
        for key, value in written.items()
        if key != for_another and (fault := text_fault(value)) is not None
    }
    try:
        model = tool.fn_metadata.arg_model.model_validate(written)
    except ValidationError as exc:
        wrong: dict[str, WrongValue] = {}
        missing: list[str] = []
        refused: set[str] = set()
        for e in exc.errors(include_url=False, include_context=False, include_input=False):
            loc = [str(x) for x in e["loc"]]
            if e["type"] == "missing" and len(loc) == 1:
                missing.append(loc[0])
                continue
            key = loc[0] if loc else ""
            refused.add(key)
            published = properties.get(key, {})
            admitted = _admitted(published, schema)
            given_type = _json_type(written.get(key))
            right_type = admitted is None or given_type in admitted
            about_type = e["type"].endswith("_type") or e["type"] in _TYPE_ERRORS
            if key in wrong or (types_only and right_type and not about_type):
                continue
            wrong[key] = WrongValue(
                expected=_type_words(published, schema),
                given=given_type,
                optional=key not in schema.get("required", ()),
                why=f"{e['msg'][:1].lower()}{e['msg'][1:]}" if right_type else None,
                at=".".join(loc) if right_type and len(loc) > 1 else None,
                about=published.get("description"),
            )
        return Values(written, written, wrong | no_text, missing, frozenset(refused | set(no_text)))
    if no_text:
        return Values(written, written, no_text, (), frozenset(no_text))
    read = model.model_dump_one_level()
    return Values(written, {k: read.get(k, v) for k, v in written.items()}, {}, (), frozenset())


def _closest(key: str, accepted: Sequence[str], required: Collection[str] = ()) -> str | None:
    """The published key a slip most plausibly meant: same letters in another
    case or with ``-`` for ``_`` first, then a close spelling, then the one
    required key it is the beginning of."""
    folded = key.casefold().replace("-", "_")
    for a in accepted:
        if a.casefold() == folded:
            return a
    near = difflib.get_close_matches(key, accepted, n=1, cutoff=0.8)
    if near:
        return near[0]
    # A short form is far from the word it shortens (``q`` against ``query``
    # scores 0.33), so it is matched as what it is: the start of one key the
    # call cannot do without, and of no other. Not of any published key: ``id``,
    # written for the entity, begins the optional ``idempotency_key`` that 239
    # tools take, and the example then carried the entity as a retry key (check
    # of 24 December 2026).
    starts = [a for a in accepted if a in required and a.casefold().startswith(folded)]
    return starts[0] if len(starts) == 1 else None


def _show(value: Any) -> str:
    # A nested mapping is shown key by key, so the arguments object of an
    # ``execute_tool`` example keeps its shape even when one value is long.
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{k!r}: {_show(v)}" for k, v in value.items()) + "}"
    text = repr(value)
    return text if len(text) <= _EXAMPLE_VALUE_CHARS else "..."


def render_call(tool: str, args: Mapping[str, Any]) -> str:
    """``tool(k=v, ...)``: the source-like form the server instructions use."""
    return f"{tool}({', '.join(f'{k}={_show(v)}' for k, v in args.items())})"


@dataclass(frozen=True, slots=True)
class Shape:
    """What a tool takes, as a check of argument keys reads it."""

    tool: str
    #: The published property list, in published order; None when it is not
    #: known, or not the caller's to know, and then only ``injected`` is
    #: checked.
    accepted: Sequence[str] | None
    #: Those of ``accepted`` a call must carry.
    required: Collection[str] = ()
    #: Keys the surface supplies itself (the credential): the refusal says to
    #: omit them, and never repeats the value written for them.
    injected: Collection[str] = ()
    #: Keys that pass without being advertised: only the credential pair, on
    #: the in-process path where no principal is bound and the pair is how the
    #: call authenticates.
    tolerated: Collection[str] = ()
    #: Reads the values of a call (:func:`read_values`); None when the tool is
    #: not known, and then no value is checked.
    read: Callable[[Mapping[str, Any]], Values] | None = None

    def takes(self, key: str, value: Any) -> bool:
        return self.read is None or key not in self.read({key: value}).refused


@dataclass(frozen=True, slots=True)
class Nested:
    """A parameter that holds another tool's arguments (``execute_tool``'s
    ``arguments``), and the shape of the tool a given call names."""

    parameter: str
    shape: Callable[[Mapping[str, Any]], Shape]


def _corrected(
    given: Mapping[str, Any], shape: Shape
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
    """The keys of ``given`` the tool takes, those a slip meant for one it
    takes under that name; why each other key is refused; and the refused ones
    that were neither a slip nor injected, for a caller that knows where else
    they belong."""
    accepted = shape.accepted
    fixed: dict[str, Any] = {}
    reasons: dict[str, str] = {}
    strays: dict[str, Any] = {}
    for k, v in given.items():
        if k in shape.tolerated or (accepted is not None and k in accepted):
            fixed[k] = v
        elif k in shape.injected:
            reasons[k] = (
                f"'{k}' is supplied from your credential on this surface: omit it, "
                "a value written here would be ignored"
            )
        elif accepted is None:
            fixed[k] = v
        elif (near := _closest(k, accepted, shape.required)) is not None and near not in given:
            reasons[k] = (
                f"'{k}' is not an argument of {shape.tool}: did you mean '{near}'? "
                "Argument names are case-sensitive"
            )
            fixed[near] = v
        else:
            reasons[k] = f"'{k}' is not an argument of {shape.tool}"
            strays[k] = v
    return fixed, reasons, strays


def _fitted(args: Mapping[str, Any], shape: Shape) -> tuple[dict[str, Any], bool]:
    """``args`` with each value in the type its key takes, and whether every
    one could be. A one-element array is the element where one is asked, and an
    element is an array of it where an array is: no other value is changed, and
    a null never is, because it would say that nothing was asked for."""
    out: dict[str, Any] = {}
    whole = True
    for key, value in args.items():
        out[key] = value
        if key in shape.tolerated or shape.takes(key, value):
            continue
        other = value[0] if isinstance(value, list) and len(value) == 1 else [value]
        if value is None or other is None or not shape.takes(key, other):
            whole = False
        else:
            out[key] = other
    return out, whole


def _object(value: Any) -> Mapping[str, Any] | None:
    """``value`` as the object it is or, written as JSON text, that it holds:
    a tool takes its object arguments in both forms."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, Mapping) else None


def argument_error(
    given: Mapping[str, Any],
    shape: Shape,
    *,
    render: Callable[[dict[str, Any]], str] | None = None,
    nested: Nested | None = None,
    hint: str | None = None,
) -> dict[str, Any] | None:
    """The refusal of a call ``shape`` does not take, or None: a key it does not
    have (``unknown``), a value its key does not take (``wrong_values``), a key
    it cannot do without (``missing``).

    ``nested`` names the parameter that holds another tool's arguments: a key
    that is not one of ours most likely belongs in there, and the example moves
    it there through that tool's own check, so the example is a call both
    levels take and a credential written beside ``name`` is not repeated in it
    (check of 8 December 2026 of task 675955a7: the example moved it, the inner
    level refused it again, and the value came back). ``render`` turns the
    corrected arguments into the example call; it defaults to ``tool(k=v, ...)``.

    A key is a key whatever its value: ``{"q": None}`` was still written, so it
    is refused like any other.
    """
    fixed, reasons, strays = _corrected(given, shape)
    typed = shape.read(fixed) if shape.read is not None else None
    supplied = {*shape.injected, *shape.tolerated}
    wrong = dict(typed.wrong) if typed is not None else {}
    missing = [k for k in typed.missing if k not in supplied] if typed is not None else []
    lacking = {shape.tool: missing} if missing else {}
    if not reasons and not wrong and not missing:
        return None
    lost = len(fixed) + len(strays) < sum(k not in shape.injected for k in given)
    if nested is not None:
        into = nested.parameter
        target = nested.shape(fixed)
        already = _object(fixed.get(into))
        if already is None:
            # A scalar or an array written there is not a set of arguments.
            lost = lost or fixed.get(into) is not None
            already = {}
        if into not in fixed and len(strays) == 1:
            ((k, v),) = strays.items()
            whole = _object(v)
            own = target.accepted is not None and (
                k in target.accepted or _closest(k, target.accepted, target.required) is not None
            )
            if whole is not None and not own:
                # ``args={...}`` with no ``arguments``: an object where one is
                # missing is that object under another name, unless the tool
                # being run has a parameter of that name to put it in.
                reasons[k] = f"'{k}' is not an argument of {shape.tool}: did you mean '{into}'?"
                already, strays = whole, {}
        # Whatever put the arguments there, a stray moved in or a slip in an
        # outer key (``Arguments``, ``Name``), they go through the check of
        # the tool they are for: left out, 374 tools of 374 repeated the
        # credential inside ``Arguments`` and showed keys the inner level
        # refuses (check at b6cef731).
        moved = {**already, **strays}
        inner, inner_reasons, _ = _corrected(moved, target)
        lost = lost or bool(set(already) & set(strays))
        lost = lost or len(inner) < sum(k not in target.injected for k in moved)
        for k in strays:
            reasons[k] = inner_reasons.pop(
                k,
                f"'{k}' is not an argument of {shape.tool}: if it is an argument of the "
                f"tool you are running, it goes inside '{into}'",
            )
        for k, why in inner_reasons.items():
            reasons.setdefault(k, why)
        if target.read is not None:
            values = target.read(inner)
            wrong |= {k: w for k, w in values.wrong.items() if k not in wrong}
            absent = [k for k in values.missing if k not in target.injected]
            if absent:
                lacking[target.tool] = absent
        inner, whole_inner = _fitted(inner, target)
        lost = lost or not whole_inner
        if moved or into in fixed:
            fixed[into] = inner
    else:
        lost = lost or bool(strays)
    fixed, whole_outer = _fitted(fixed, shape)
    lost = lost or not whole_outer or bool(lacking)
    error: dict[str, Any] = {"code": INVALID_ARGUMENTS, "tool": shape.tool}
    said = list(reasons.values())
    if reasons:
        error["unknown"] = list(reasons)
        error["accepted"] = list(shape.accepted or ())
    if wrong:
        error["wrong_values"] = {k: w.fields() for k, w in wrong.items()}
        said += [w.sentence(k) for k, w in wrong.items()]
    if lacking:
        error["missing"] = [k for keys in lacking.values() for k in keys]
        said += [f"{t} is missing {', '.join(map(repr, keys))}" for t, keys in lacking.items()]
    detail = "; ".join(said) + "."
    if reasons:
        takes = ", ".join(error["accepted"]) or "no arguments"
        detail += f" {shape.tool} takes: {takes}."
    error["detail"] = detail
    # An example is the caller's own call, so it is given only when it says
    # everything the call said, a credential aside. One that left a value out
    # was a different call that runs: with the filter gone it answered the
    # unfiltered total, 3 for 0 (check of 21 December 2026). And only when the
    # tool would take it: one that kept a list under a name that takes an id
    # was refused in turn, with an internal error (25 December 2026).
    if not lost:
        error["example"] = (render or (lambda a: render_call(shape.tool, a)))(fixed)
    if hint is not None:
        error["hint"] = hint
    return {"error": error}


def refusal_text(envelope: Mapping[str, Any]) -> str:
    """The envelope as the text of an MCP error result: the same JSON the
    inner level returns as a value, so both read the same."""
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))


class ClosedArgsFastMCP(FastMCP):
    """A FastMCP server whose tools take exactly the keys they publish, with
    values of the types they publish.

    Every tool registered here publishes ``additionalProperties: false``, and
    every call through :meth:`call_tool` -- which is what the gateway and
    the registry surface dispatch to -- is checked against that same
    property list before FastMCP's argument model gets the chance to drop a
    key, or to refuse a value in a text of its own. The refusal is raised as a
    ``ToolError``, which the MCP layer turns into an ``isError`` result whose
    text is the envelope.
    """

    def __init__(
        self, *args: Any, nested_arguments: Mapping[str, Nested] | None = None, **kwargs: Any
    ) -> None:
        """``nested_arguments`` maps a tool to its parameter that holds another
        tool's arguments (``execute_tool``'s ``arguments`` on the gateway), so a
        key refused one level up is shown moved into it."""
        super().__init__(*args, **kwargs)
        self._nested_arguments = dict(nested_arguments or {})

    def add_tool(self, fn: Any, name: str | None = None, *args: Any, **kwargs: Any) -> None:
        super().add_tool(fn, name, *args, **kwargs)
        tool = self._tool_manager.get_tool(name or fn.__name__)
        if tool is not None:
            tool.parameters = closed_schema(tool.parameters)
            meta = tool.fn_metadata
            tool.fn_metadata = _Metadata(
                arg_model=meta.arg_model,
                output_schema=meta.output_schema,
                output_model=meta.output_model,
                wrap_output=meta.wrap_output,
                takes_text=frozenset(
                    key
                    for key, published in tool.parameters["properties"].items()
                    if "string" in (_admitted(published, tool.parameters) or ())
                ),
            )

    def argument_refusal(
        self, name: str, arguments: Mapping[str, Any], *, injected: Collection[str] = ()
    ) -> dict[str, Any] | None:
        """The refusal for a call to ``name``, or None. ``injected`` names the
        keys a transport that serves these tools supplies itself, and hides
        from the schemas it publishes."""
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            return None  # FastMCP's own unknown-tool error says it better
        published = [p for p in tool.parameters.get("properties", {}) if p not in injected]
        nested = self._nested_arguments.get(name)
        return argument_error(
            arguments,
            Shape(
                tool=name,
                accepted=published,
                required=tool.parameters.get("required", ()),
                injected=injected,
                read=partial(read_values, tool, for_another=nested.parameter if nested else None),
            ),
            nested=nested,
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        with shielded(f"tool={name!r}", arguments):
            refusal = self.argument_refusal(name, arguments or {})
            if refusal is not None:
                raise ToolError(refusal_text(refusal))
            return await super().call_tool(name, arguments)

    async def list_tools(self) -> list[MCPTool]:
        with shielded("tools/list"):
            return await super().list_tools()


__all__ = [
    "INVALID_ARGUMENTS",
    "ClosedArgsFastMCP",
    "Nested",
    "Shape",
    "argument_error",
    "closed_schema",
    "read_values",
    "refusal_text",
    "render_call",
]
