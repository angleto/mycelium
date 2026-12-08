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
something other than what was named. The stdio transport, which serves every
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


def _closest(key: str, accepted: Sequence[str]) -> str | None:
    """The published key a slip most plausibly meant: same letters in another
    case or with ``-`` for ``_`` first, then a close spelling."""
    folded = key.casefold().replace("-", "_")
    for a in accepted:
        if a.casefold() == folded:
            return a
    near = difflib.get_close_matches(key, accepted, n=1, cutoff=0.8)
    return near[0] if near else None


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


def unknown_argument_error(
    *,
    tool: str,
    given: Mapping[str, Any],
    accepted: Sequence[str],
    render: Callable[[dict[str, Any]], str] | None = None,
    injected: Collection[str] = (),
    tolerated: Collection[str] = (),
    nested_in: str | None = None,
    hint: str | None = None,
) -> dict[str, Any] | None:
    """The refusal for the keys of ``given`` outside ``accepted``, or None.

    ``accepted`` is the published property list, in published order.
    ``injected`` names keys the surface supplies itself (the credential), so
    the refusal says to omit them rather than to look for them elsewhere.
    ``tolerated`` names keys that pass without being advertised: only the
    credential pair, on the in-process path where no principal is bound and
    the pair is how the call authenticates (the registry schema, which the
    stdio transport publishes, does list them).
    ``nested_in`` names the parameter that holds another tool's arguments
    (``execute_tool``'s ``arguments``): a key that is not one of ours most
    likely belongs in there, and the example moves it there. ``render`` turns
    the corrected arguments into the example call; it defaults to
    ``tool(k=v, ...)``.

    A key is a key whatever its value: ``{"q": None}`` was still written, so it
    is refused like any other. An absent key is not checked here at all.
    """
    unknown = [k for k in given if k not in accepted and k not in tolerated]
    if not unknown:
        return None
    reasons: list[str] = []
    fixed: dict[str, Any] = {}
    moved: dict[str, Any] = {}
    for k, v in given.items():
        if k in accepted or k in tolerated:
            fixed.setdefault(k, v)
            continue
        if k in injected:
            reasons.append(
                f"'{k}' is supplied from your credential on this surface: omit it, "
                "a value written here would be ignored"
            )
            continue
        near = _closest(k, accepted)
        if near is not None and near not in given:
            reasons.append(
                f"'{k}' is not an argument of {tool}: did you mean '{near}'? "
                "Argument names are case-sensitive"
            )
            fixed[near] = v
        elif nested_in is not None:
            reasons.append(
                f"'{k}' is not an argument of {tool}: if it is an argument of the tool "
                f"you are running, it goes inside '{nested_in}'"
            )
            moved[k] = v
        else:
            reasons.append(f"'{k}' is not an argument of {tool}")
    if nested_in is not None and moved:
        inner = fixed.get(nested_in)
        fixed[nested_in] = {**(inner if isinstance(inner, Mapping) else {}), **moved}
    takes = ", ".join(accepted) if accepted else "no arguments"
    error: dict[str, Any] = {
        "code": INVALID_ARGUMENTS,
        "tool": tool,
        "unknown": unknown,
        "accepted": list(accepted),
        "detail": f"{'; '.join(reasons)}. {tool} takes: {takes}.",
        "example": (render or (lambda a: render_call(tool, a)))(fixed),
    }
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
    every call through :meth:`call_tool` -- which is what both the stdio and
    the streamable-HTTP transports dispatch to -- is checked against that same
    property list before FastMCP's argument model gets the chance to drop a
    key. The refusal is raised as a ``ToolError``, which the MCP layer turns
    into an ``isError`` result whose text is the envelope.
    """

    def __init__(
        self, *args: Any, nested_arguments: Mapping[str, str] | None = None, **kwargs: Any
    ) -> None:
        """``nested_arguments`` maps a tool to its parameter that holds another
        tool's arguments (``{"execute_tool": "arguments"}`` on the gateway), so
        a key refused one level up is shown moved into it."""
        super().__init__(*args, **kwargs)
        self._nested_arguments = dict(nested_arguments or {})

    def add_tool(self, fn: Any, name: str | None = None, *args: Any, **kwargs: Any) -> None:
        super().add_tool(fn, name, *args, **kwargs)
        tool = self._tool_manager.get_tool(name or fn.__name__)
        if tool is not None:
            tool.parameters = closed_schema(tool.parameters)

    def argument_refusal(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any] | None:
        """The refusal for a call to ``name``, or None."""
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            return None  # FastMCP's own unknown-tool error says it better
        return unknown_argument_error(
            tool=name,
            given=arguments,
            accepted=list(tool.parameters.get("properties", {})),
            nested_in=self._nested_arguments.get(name),
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        refusal = self.argument_refusal(name, arguments or {})
        if refusal is not None:
            raise ToolError(refusal_text(refusal))
        return await super().call_tool(name, arguments)


__all__ = [
    "INVALID_ARGUMENTS",
    "ClosedArgsFastMCP",
    "closed_schema",
    "refusal_text",
    "render_call",
    "unknown_argument_error",
]
