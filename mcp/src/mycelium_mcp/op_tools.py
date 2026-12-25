"""Bind registry operations as MCP tools (ADR-0068).

A bound tool is generated from its operation: the input schema is the
operation's argument model, the description its docstring, the annotations
its kind, the scope its access. What stays here is what is genuinely the
transport's: the legacy ``token`` / ``org_id`` parameters, how the session is
opened, and how the answer is wrapped for a client that already reads it in
a given shape.

The tool's scope entry is WRITTEN by the binding, never by hand: binding a
name that ``TOOL_SCOPES`` already lists is refused at import, so the two can
never disagree about what a tool costs.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from mycelium_core import operations as ops
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.services import decision_requests as decisions_svc
from mycelium_mcp import read_budget, row_pages, tool_scopes

#: tool name -> operation id, for every bound tool.
TOOL_OPERATIONS: dict[str, str] = {}

#: tool name -> the operation arguments it does not offer (``fixed``), so a
#: check of the tool against its operation can tell a decision from a drift.
TOOL_FIXED: dict[str, frozenset[str]] = {}

#: tool name -> the long texts of its answer (``texts``), so a check of the
#: answer's free-text fields can tell a budgeted one from one left whole.
TOOL_TEXTS: dict[str, tuple[read_budget.Mark, ...]] = {}

OpenCtx = Callable[[str, str], AbstractAsyncContextManager[ops.OpCtx]]


#: The scope a proposal costs: asking the person, never deciding.
PROPOSE_SCOPE = "person:propose"

#: Put before the description of an act reserved to a person, which this
#: surface proposes instead of doing (task 6568cd4d).
PROPOSE_NOTE = (
    "PROPOSES, for the person to confirm: an act reserved to a person. Calling "
    "this does not do it. It answers status 'pending' with a decision_url; the "
    "person reads the act and confirms it in their own session (the web app, the "
    "phone, a terminal they unlocked), and it runs then as theirs, recording you as "
    "the proposer. Give the person the link, and read where it stands with "
    "decision_status. It expires, is answered once, and is refused if the arguments "
    "or what it touches change before the person confirms.\n\nThe act:"
)


async def _propose(
    open_ctx: OpenCtx, token: str, org_id: str, op: ops.Operation, arguments: Any
) -> Any:
    async with open_ctx(token, org_id) as ctx:
        row = await decisions_svc.propose_act(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            operation=op.id,
            params=arguments,
        )
        return {
            "status": "pending",
            "decision_id": str(row.id),
            "operation": op.id,
            "decision_url": decisions_svc.url(row.id, row.org_id),
            # Set by the database on every request about an act (0097).
            "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        }


#: Appended to the description of a tool bound with ``lean_answer=True``, so the
#: rule the reader needs to read the answer travels with it.
LEAN_NOTE = "Fields that are null, false or empty are left out of the answer."


def lean(value: Any, *, top: bool = True, keep: frozenset[str] = frozenset()) -> Any:
    """Drop the keys whose value is null, false or empty, at every depth.

    The cheap default shape of an MCP answer (ADR-0064): an absent key reads
    as its zero value, and a note carries a dozen fields that are null or
    false on most rows. ``0`` is kept: an ``ord`` or a count of zero is
    information, not an absence. So are the empty containers of the answer
    itself (``items``, ``parts``): only those inside a row go. ``keep``
    names top-level keys a contract promises whatever their value, such as
    the ``next_cursor`` and ``truncated`` of every paged list."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            v = lean(v, top=False)
            empty_container = v == [] or v == {}
            # The answer's own containers stay even when empty: an empty
            # page is ``{"items": []}``, not ``{}``, which a reader of
            # ``items`` would take for a malformed answer.
            if top and k in keep:
                out[k] = v
                continue
            if v is None or v is False or v == "" or (empty_container and not top):
                continue
            out[k] = v
        return out
    if isinstance(value, list):
        return [lean(v, top=False) for v in value]
    return value


def _parameters(
    op: ops.Operation,
    defaults: dict[str, Any] | None = None,
    fixed: dict[str, Any] | None = None,
) -> list[inspect.Parameter]:
    """``token`` and ``org_id`` first, as every hand-written tool declares
    them, then one parameter per field of the argument model, carrying the
    field's bounds and description so the published schema states them."""
    out = [
        inspect.Parameter("token", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=str),
        inspect.Parameter("org_id", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=str),
    ]
    for name, fi in op.params.model_fields.items():
        if fixed and name in fixed:
            continue
        extra: list[Any] = list(fi.metadata)
        if fi.description:
            extra.append(Field(description=fi.description))
        annotation: Any = Annotated[(fi.annotation, *extra)] if extra else fi.annotation
        if defaults and name in defaults:
            default = defaults[name]
        else:
            # Made here when the model makes it: without it a field with a
            # factory was published as required, and refused when left out.
            default = (
                inspect.Parameter.empty
                if fi.is_required()
                else fi.get_default(call_default_factory=True)
            )
        out.append(
            inspect.Parameter(
                name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=annotation,
                default=default,
            )
        )
    return out


def bind_tool(
    registry: FastMCP,
    open_ctx: OpenCtx,
    op_id: str,
    *,
    name: str,
    present: Callable[[Any], Any] | None = None,
    defaults: dict[str, Any] | None = None,
    fixed: dict[str, Any] | None = None,
    lean_answer: bool = False,
    extras: dict[str, tuple[Any, Any, str]] | None = None,
    lean_keep: frozenset[str] = frozenset(),
    texts: tuple[read_budget.Mark, ...] = (),
    read_by: str | None = None,
) -> Callable[..., Any]:
    """Expose ``op_id`` as the MCP tool ``name``.

    ``present`` reshapes the JSON answer for the tool's existing readers
    (``{"pending": [...]}`` around a list, for instance). It receives the
    operation's dumped result and must not add data the read model does not
    carry: that is how a field reaches one surface and not the other.

    ``defaults`` changes the default of an argument on this surface only,
    where its readers usually want the other value (a model reading
    ``parts`` does not want the joined ``transcript`` too). ``fixed`` goes
    further: the argument is not offered on this surface at all and always
    takes the given value, for an option this surface cannot honour (the
    whole text of a reading, which no MCP client takes in one result).
    ``lean_answer``
    leaves out null, false and empty fields, and says so in the
    description.

    ``extras`` are arguments of this surface only, ``{name: (type, default,
    description)}``: they shape the answer (which columns to keep), never
    which rows the operation returns, and they reach ``present`` as keyword
    arguments instead of reaching the operation.

    ``texts`` names the long texts of the operation's answer, by path in its
    dumped shape (before ``present``), with the kind and
    the id that address each for ``read_text``. They are cut where every
    tool's answer is, by the registry (``read_budget``), and not here.

    ``read_by`` is for an operation that writes and echoes lists: the call
    that reads what it wrote, with the answer's own fields in braces. A list
    the answer has to cut names it, since a write is not run again to go on
    (``row_pages.read_by``)."""
    op = ops.get(op_id)
    if op.only == "rest":
        raise RuntimeError(f"{op_id} is declared REST-only ({op.why}); it cannot bind {name}")
    if name in TOOL_OPERATIONS:
        raise RuntimeError(f"tool {name} is bound twice")
    if name in tool_scopes.TOOL_SCOPES or name in tool_scopes.DYNAMIC_TOOL_SCOPES:
        raise RuntimeError(
            f"tool {name} binds {op_id}, so its scope comes from the operation: "
            "remove its hand-written TOOL_SCOPES entry"
        )

    unknown = sorted((set(defaults or {}) | set(fixed or {})) - set(op.params.model_fields))
    if unknown:
        raise RuntimeError(f"tool {name}: defaults for {unknown}, not arguments of {op_id}")
    params = _parameters(op, defaults, fixed)
    for xname, (xtype, xdefault, xdoc) in (extras or {}).items():
        if xname in op.params.model_fields:
            raise RuntimeError(f"tool {name}: extra {xname} shadows an argument of {op_id}")
        params.append(
            inspect.Parameter(
                xname,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=Annotated[xtype, Field(description=xdoc)],
                default=xdefault,
            )
        )
    proposes = op.access is HUMAN_ONLY
    if proposes and (present is not None or extras or lean_answer):
        raise RuntimeError(f"tool {name}: a proposal answers its own shape, not the act's")
    description = f"{op.doc}\n\n{LEAN_NOTE}" if lean_answer else op.doc
    if proposes:
        description = f"{PROPOSE_NOTE} {description}"
    signature = inspect.Signature(params, return_annotation=Any)

    async def tool(*args: Any, **kwargs: Any) -> Any:
        # Positional calls bind like the hand-written tools did, so a Python
        # caller (a test, an eval scenario) can keep calling it either way.
        bound = signature.bind(*args, **kwargs)
        # This surface's defaults, which may differ from the model's.
        bound.apply_defaults()
        kwargs = dict(bound.arguments)
        token = kwargs.pop("token", "")
        org_id = kwargs.pop("org_id", "")
        shaping = {x: kwargs.pop(x) for x in (extras or {})}
        arguments = op.parse({**kwargs, **(fixed or {})})
        if proposes:
            return await _propose(open_ctx, token, org_id, op, arguments)
        async with open_ctx(token, org_id) as ctx:
            result = await op(ctx, arguments)
        # Marked before ``present`` reshapes it, so a mark names a text by
        # its path in the operation's own answer, which is the shape the
        # registry walk in the tests checks the marks against.
        data = read_budget.mark(op.dump(result), texts)
        if present is not None:
            data = present(data, **shaping) if extras else present(data)
        return lean(data, keep=lean_keep) if lean_answer else data

    tool.__name__ = tool.__qualname__ = name
    tool.__doc__ = description
    tool.__signature__ = signature  # type: ignore[attr-defined]
    tool.__annotations__ = {p.name: p.annotation for p in params} | {"return": Any}
    # What the answer can carry, which ``Any`` does not say (``row_pages``).
    # ``present`` may make a list of anything, so of its answer nothing is said.
    # A proposal answers one row, its own, whatever the act would: the act's
    # answer is in ``decision_status`` once the person has confirmed.
    answer = dict[str, str | None] if proposes else op.result
    tool.__answer__ = answer if present is None else Any  # type: ignore[attr-defined]
    if read_by is not None:
        row_pages.read_by(read_by)(tool)

    # What the registry hands back is the callable a client reaches, the
    # answer rendered (``read_budget``), and that is what a Python caller of
    # this binding gets too.
    registered = registry.tool(
        name=name,
        description=description,
        annotations=ToolAnnotations(
            readOnlyHint=op.kind is ops.Kind.READ,
            destructiveHint=op.kind is ops.Kind.DESTRUCTIVE,
        ),
        structured_output=False,
    )(tool)
    access = op.access
    if access is ops.META:
        tool_scopes.TOOL_SCOPES[name] = None
    elif isinstance(access, str | frozenset):
        tool_scopes.TOOL_SCOPES[name] = access
    elif proposes:
        tool_scopes.TOOL_SCOPES[name] = PROPOSE_SCOPE
    else:
        raise RuntimeError(f"{op_id}: access {access!r} has no scope on this surface")
    TOOL_OPERATIONS[name] = op_id
    if fixed:
        TOOL_FIXED[name] = frozenset(fixed)
    TOOL_TEXTS[name] = texts
    return registered


__all__ = [
    "LEAN_NOTE",
    "PROPOSE_NOTE",
    "PROPOSE_SCOPE",
    "TOOL_FIXED",
    "TOOL_OPERATIONS",
    "TOOL_TEXTS",
    "OpenCtx",
    "bind_tool",
    "lean",
]
