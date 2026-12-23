"""One rule for argument keys, on every MCP level: a key the tool does not
publish is refused by name, never dropped.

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
- :func:`unknown_argument_error` is the check, against the same property set
  the schema publishes, so the two cannot disagree (parity is tested over
  every tool);
- :class:`ClosedArgsFastMCP` applies both to everything a FastMCP server
  registers and calls; the gateway reuses the function for the inner level,
  which it dispatches without going through FastMCP.

The refusal is written for a model to correct itself in one step: which key,
where it belonged, and the call in the right shape with the caller's own
values. Nothing is folded or moved silently -- a case-insensitive match or a
key lifted into ``arguments`` would be a second, unpublished calling
convention -- the refusal only suggests.

Only top-level keys are checked. A parameter whose value is itself an object
is validated by the tool (or by its argument model) as before.
"""

from __future__ import annotations

import difflib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

#: The code every argument-shape refusal carries, on both levels and both
#: transports. It is the one ``execute_tool`` already returned for a missing
#: or mistyped argument, so a client has one code to branch on.
INVALID_ARGUMENTS = "invalid_arguments"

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


def _object(value: Any) -> Mapping[str, Any] | None:
    """``value`` as the object it is or, written as JSON text, that it holds:
    a tool takes its object arguments in both forms."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, Mapping) else None


def unknown_argument_error(
    given: Mapping[str, Any],
    shape: Shape,
    *,
    render: Callable[[dict[str, Any]], str] | None = None,
    nested: Nested | None = None,
    hint: str | None = None,
) -> dict[str, Any] | None:
    """The refusal for the keys of ``given`` the tool does not take, or None.

    ``nested`` names the parameter that holds another tool's arguments: a key
    that is not one of ours most likely belongs in there, and the example moves
    it there through that tool's own check, so the example is a call both
    levels take and a credential written beside ``name`` is not repeated in it
    (check of 8 December 2026 of task 675955a7: the example moved it, the inner
    level refused it again, and the value came back). ``render`` turns the
    corrected arguments into the example call; it defaults to ``tool(k=v, ...)``.

    A key is a key whatever its value: ``{"q": None}`` was still written, so it
    is refused like any other. An absent key is not checked here at all.
    """
    fixed, reasons, strays = _corrected(given, shape)
    if not reasons:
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
        if moved or into in fixed:
            fixed[into] = inner
    else:
        lost = lost or bool(strays)
    unknown = list(reasons)
    accepted = list(shape.accepted or ())
    takes = ", ".join(accepted) if accepted else "no arguments"
    error: dict[str, Any] = {
        "code": INVALID_ARGUMENTS,
        "tool": shape.tool,
        "unknown": unknown,
        "accepted": accepted,
        "detail": f"{'; '.join(reasons.values())}. {shape.tool} takes: {takes}.",
    }
    # An example is the caller's own call, so it is given only when it says
    # everything the call said, a credential aside. One that left a value out
    # was a different call that runs: with the filter gone it answered the
    # unfiltered total, 3 for 0 (check of 21 December 2026).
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
    """A FastMCP server whose tools take exactly the keys they publish.

    Every tool registered here publishes ``additionalProperties: false``, and
    every call through :meth:`call_tool` -- which is what the gateway and
    the registry surface dispatch to -- is checked against that same
    property list before FastMCP's argument model gets the chance to drop a
    key. The refusal is raised as a ``ToolError``, which the MCP layer turns
    into an ``isError`` result whose text is the envelope.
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
        return unknown_argument_error(
            arguments,
            Shape(
                tool=name,
                accepted=published,
                required=tool.parameters.get("required", ()),
                injected=injected,
            ),
            nested=self._nested_arguments.get(name),
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        refusal = self.argument_refusal(name, arguments or {})
        if refusal is not None:
            raise ToolError(refusal_text(refusal))
        return await super().call_tool(name, arguments)


__all__ = [
    "INVALID_ARGUMENTS",
    "ClosedArgsFastMCP",
    "Nested",
    "Shape",
    "closed_schema",
    "refusal_text",
    "render_call",
    "unknown_argument_error",
]
