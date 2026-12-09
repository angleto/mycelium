"""The ``worker_id`` argument of every MCP tool that writes (docs/adr/0115).

Several sessions share one credential, and the worker the server minted for
each (``worker_open``) is the only thing that tells them apart. Since the
transport is stateless there is no connection to hang it on, so it travels as
an ordinary argument, the choice ADR-0063 made for the possession verbs. What
this module adds is that it is accepted in ONE place for the whole registry:
:class:`Registry` gives every write tool the argument when the tool is
registered, hand-written and registry-bound alike, and puts its value where
``server._tenant`` reads it when it opens the call's session. From there
``tenant_session`` validates it and the database stamps it on every revision
and activity row the call writes. No tool reads it, and none can forget it.

A tool is a write when it says so: a registry-bound tool by its operation's
kind (the read-only annotation ``op_tools`` sets), a hand-written one by the
scope it costs, which is a read only when every key that satisfies it is a
``:read`` key. A tool absent from both scope maps counts as a write, the
side on which a mistake costs an optional argument rather than a write with
no author.

A tool that already declares ``worker_id`` keeps its own parameter, and its
value is the call's worker too (:func:`with_worker`).

What it does not cover: a Python caller that calls a tool's module-level
function is calling the wrapped function and can pass the argument, but one
that opens ``tenant_session`` itself is not a transport and names whatever it
passes there.
"""

from __future__ import annotations

import functools
import inspect
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from typing import Annotated, Any, cast

from mcp.server.fastmcp import FastMCP
from mcp.types import AnyFunction, ContentBlock, Icon, ToolAnnotations
from mcp.types import Tool as MCPTool
from pydantic import Field

from mycelium_core.errors import NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_mcp import tool_scopes

WORKER_ARG = "worker_id"

# Short on purpose: it is published on every write tool, about 220 of them,
# and a first wording of 240 bytes added 56,000 to the 176,863 bytes of the
# registry's input schemas (this one, 33,000). The repair for a missing one is in the refusal
# (``task.write.needs_worker``) and in the server instructions.
WORKER_DOC = "Your worker_open id; this write is recorded as that worker's."

#: The worker the current tool call named, for ``server._tenant``.
_WORKER: ContextVar[uuid.UUID | None] = ContextVar("_WORKER", default=None)


def current_worker() -> uuid.UUID | None:
    return _WORKER.get()


def _parse(raw: object) -> uuid.UUID | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, uuid.UUID):
        return raw
    try:
        return uuid.UUID(str(raw).strip())
    except ValueError:
        # Not an id any worker has: the answer to any other unknown worker.
        raise NotFoundError(MessageCode.WORKER_NOT_FOUND) from None


def writes(name: str, annotations: ToolAnnotations | None) -> bool:
    """Whether the tool ``name`` writes, from what it declares."""
    if annotations is not None and annotations.readOnlyHint is not None:
        return not annotations.readOnlyHint
    dynamic = tool_scopes.DYNAMIC_TOOL_SCOPES.get(name)
    if dynamic is not None:
        keys = dynamic[1]
    elif name in tool_scopes.TOOL_SCOPES:
        required = tool_scopes.required_keys(name)
        if required is None:
            return False  # META: whoami, help, ping
        keys = required
    else:
        return True
    return not all(k.endswith(":read") for k in keys)


def with_worker(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` with a keyword-only ``worker_id`` that sets the call's worker.

    A tool that declares ``worker_id`` itself keeps its parameter, and its
    value is the call's worker as well: the possession verbs act as that
    worker, and ``worker_close`` closes the caller's own (a model may close
    no other, ``agent_workers.close_worker``). Without this, a verb that
    writes before it reaches ``resolve_holder`` (``escalate_task`` on a task
    nobody holds) would write unattributed, and be refused on a task."""
    sig = inspect.signature(fn, eval_str=True)
    own = WORKER_ARG in sig.parameters
    if own:
        new_sig = sig
    else:
        param = inspect.Parameter(
            WORKER_ARG,
            inspect.Parameter.KEYWORD_ONLY,
            # A plain string with an empty default rather than ``str | None``:
            # the optional form publishes an ``anyOf`` with a null branch on
            # every write tool (measured over the registry's input schemas,
            # 176,863 bytes before the argument: 40,260 more for that form,
            # 33,000 for this one). Empty is "none named".
            default="",
            annotation=Annotated[str, Field(description=WORKER_DOC)],
        )
        params = list(sig.parameters.values())
        at = len(params)
        if params and params[-1].kind is inspect.Parameter.VAR_KEYWORD:
            at -= 1
        new_sig = sig.replace(parameters=[*params[:at], param, *params[at:]])

    def named(args: tuple[Any, ...], kwargs: dict[str, Any]) -> uuid.UUID | None:
        if not own:
            return _parse(kwargs.pop(WORKER_ARG, None))
        try:
            bound = new_sig.bind_partial(*args, **kwargs)
        except TypeError:
            return None  # the call itself is malformed, and ``fn`` says so
        return _parse(bound.arguments.get(WORKER_ARG))

    # A call that names no worker leaves the one already in force: none, for a
    # call a transport dispatches (each runs in a context of its own), or the
    # worker of the call it runs inside, so one call is one worker however its
    # work is split. A session whose every call names the same worker is how
    # the test suite stands for an agent on stdio (``tests_helpers``).
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            worker = named(args, kwargs)
            reset = _WORKER.set(worker) if worker is not None else None
            try:
                return await fn(*args, **kwargs)
            finally:
                if reset is not None:
                    _WORKER.reset(reset)

    else:

        @functools.wraps(fn)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            worker = named(args, kwargs)
            reset = _WORKER.set(worker) if worker is not None else None
            try:
                return fn(*args, **kwargs)
            finally:
                if reset is not None:
                    _WORKER.reset(reset)

    # What FastMCP builds the input schema from, and what a caller binds to.
    cast(Any, wrapped).__signature__ = new_sig
    wrapped.__annotations__ = {p.name: p.annotation for p in new_sig.parameters.values()} | {
        "return": new_sig.return_annotation
    }
    return wrapped


#: What a transport that serves the registry directly puts around each call:
#: it publishes the caller and yields the refusal to answer instead of running
#: the tool, or None. ``arguments`` are the call's as the client sent them.
CallGuard = Callable[[str, dict[str, Any]], AbstractAsyncContextManager[dict[str, Any] | None]]

#: Which of the named tools that transport's caller may see listed.
ListGuard = Callable[[list[str]], Awaitable[set[str]]]


class Registry(FastMCP):
    """The tool registry, whose write tools take ``worker_id``.

    Extends the public ``tool`` decorator rather than editing tools after
    registration: the argument has to be in the signature FastMCP builds the
    input schema from, and the function a Python caller gets back is the
    one the transport calls.

    A transport that serves this registry itself (stdio, ``main``) installs
    guards with :meth:`serve_guarded`: every call then runs inside ``guard``,
    ``tools/list`` shows only what ``listing`` lets the caller see, and the
    ``hidden`` arguments, which the transport injects, are left out of the
    schemas and passed empty. A registry with no guard is
    the test suite's and the gateway's, whose callers publish the caller
    themselves."""

    _guard: CallGuard | None = None
    _listing: ListGuard | None = None
    _hidden: tuple[str, ...] = ()

    def serve_guarded(
        self, guard: CallGuard, *, listing: ListGuard, hidden: tuple[str, ...]
    ) -> None:
        self._guard = guard
        self._listing = listing
        self._hidden = hidden

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        if self._listing is None:
            return tools
        visible = await self._listing([t.name for t in tools])
        # A new schema per tool: FastMCP hands out the registered tool's own
        # dict, which ``call_tool`` reads to know what to inject.
        return [
            t.model_copy(update={"inputSchema": self._without_hidden(t.inputSchema)})
            for t in tools
            if t.name in visible
        ]

    def _without_hidden(self, schema: dict[str, Any]) -> dict[str, Any]:
        out = dict(schema)
        out["properties"] = {
            k: v for k, v in schema.get("properties", {}).items() if k not in self._hidden
        }
        if "required" in schema:
            out["required"] = [r for r in schema["required"] if r not in self._hidden]
        return out

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        if self._guard is None:
            return await super().call_tool(name, arguments)
        async with self._guard(name, arguments) as refusal:
            if refusal is not None:
                return refusal
            tool = self._tool_manager.get_tool(name)
            declared = (tool.parameters or {}).get("properties", {}) if tool else {}
            injected = {p: "" for p in self._hidden if p in declared}
            return await super().call_tool(name, {**arguments, **injected})

    def tool(
        self,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons: list[Icon] | None = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> Callable[[AnyFunction], AnyFunction]:
        register = super().tool(
            name,
            title=title,
            description=description,
            annotations=annotations,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )

        def decorator(fn: AnyFunction) -> AnyFunction:
            tool_fn = with_worker(fn) if writes(name or fn.__name__, annotations) else fn
            register(tool_fn)
            return tool_fn

        return decorator


__all__ = [
    "WORKER_ARG",
    "WORKER_DOC",
    "CallGuard",
    "ListGuard",
    "Registry",
    "current_worker",
    "with_worker",
    "writes",
]
