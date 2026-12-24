"""Whether the caller of a tool may make a call, decided in one place: by the
gateway before it runs one, and by the render of an answer
(``read_budget``) before it names one, so that a caller is not sent to a call
its credential is refused (task 0fa73a5c)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any

from mycelium_mcp.tool_scopes import (
    DYNAMIC_TOOL_SCOPES,
    TOOL_SCOPES,
    required_keys,
    required_scope_for_call,
)

# The bound assistant's granted scope list, published with the principal
# (task c19f2f63, enabler B). ``None`` for a bare token: every scope key (see
# ``permits``). A ContextVar of its own, not folded into the principal, so the
# many 3-tuple readers of that one are untouched and the gate filters every
# tool from memory with no DB round-trip.
PRINCIPAL_SCOPE: ContextVar[list[str] | None] = ContextVar("_PRINCIPAL_SCOPE", default=None)


def permits(tool_name: str, arguments: dict[str, Any] | None = None) -> bool:
    """Whether the current principal may invoke ``tool_name`` (task c19f2f63,
    enabler B). Pure/in-memory: reads the scope list published into
    ``PRINCIPAL_SCOPE`` by the HTTP bearer middleware.

    - ``PRINCIPAL_SCOPE`` is None -> every scope key: an agent token with
      no assistant bound (what ``mycelium auth login`` stores), on either
      transport. It does no act reserved to a person: its tool only proposes
      it, for the person to confirm in the app (``tools_person_acts``,
      ``person:propose``).
    - the tool maps to ``None`` in ``TOOL_SCOPES`` -> META (whoami/help/ping):
      always allowed so an agent can bootstrap and discover its own scope.
    - the tool is absent from both maps -> FAIL-CLOSED, denied (a drift-guard
      test keeps them jointly total so this never bites a real tool).
    - otherwise the granted list must contain the tool's required key, or
      ANY ONE of them where the entry is an any-of set.

    ``arguments`` distinguishes two contexts for an argument-dependent tool
    (``DYNAMIC_TOOL_SCOPES``):
    - ``None`` = a LISTING check (search_tools / describe_tools): the tool is
      permitted if the assistant holds ANY scope it could require, so a
      kind-multiplexing tool stays discoverable for the kinds it may use.
    - a dict (the concrete call, possibly empty) = ENFORCEMENT: the required
      scope is resolved from those arguments; an indeterminate kind fails
      closed. Static tools ignore ``arguments`` entirely."""
    scope = PRINCIPAL_SCOPE.get()
    if scope is None:
        return True
    dyn = DYNAMIC_TOOL_SCOPES.get(tool_name)
    if dyn is not None:
        resolver, possible = dyn
        if arguments is None:
            return bool(possible & set(scope))
        req_dyn = resolver(arguments)
        return req_dyn is not None and req_dyn in scope
    if tool_name not in TOOL_SCOPES:
        return False  # UNMAPPED, and not dynamic either: fail closed
    req = required_keys(tool_name)
    if req is None:
        return True  # META
    # A set means ANY ONE of these keys is enough. A single-key entry
    # normalises to a one-element set, so there is one comparison here
    # rather than a branch per value shape.
    return bool(req & set(scope))


def lacking(tool_name: str, arguments: dict[str, Any] | None = None) -> str | None:
    """The scope the caller has not and ``tool_name`` asks for; None when it
    may make the call. Where any one of several is enough, all are said."""
    if permits(tool_name, arguments):
        return None
    if arguments is not None and tool_name in DYNAMIC_TOOL_SCOPES:
        return str(required_scope_for_call(tool_name, arguments))
    return " or ".join(sorted(required_keys(tool_name) or ()))


def needs(asks: Iterable[str]) -> dict[str, list[str]]:
    """The scopes the caller has not among those of the calls ``asks`` write
    out, each with the tools that ask for it: what an answer says beside a
    call it names that its own reader is refused, so that the reader asks for
    the scope and not for the call. An ask is one call for a reader to copy,
    or several with commas between them."""
    out: dict[str, set[str]] = {}
    if PRINCIPAL_SCOPE.get() is None:
        return {}
    for ask in asks:
        cursors = _CURSOR.findall(ask)
        # A quoted argument (the title a memory search is made with) names none.
        for tool in _CALL.findall(_QUOTED.sub("", ask)):
            if tool == "read_text":
                lacks = {lacking(tool, {"cursor": c}) for c in cursors}
            elif tool in TOOL_SCOPES or tool in DYNAMIC_TOOL_SCOPES:
                lacks = {lacking(tool)}
            else:
                continue
            for scope in lacks - {None}:
                out.setdefault(str(scope), set()).add(tool)
    return {scope: sorted(tools) for scope, tools in sorted(out.items())}


_QUOTED = re.compile(r"""'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*\"""")
_CALL = re.compile(r"\b(\w+)\(")
_CURSOR = re.compile(r"read_text\(cursor='([^']*)'\)")


__all__ = ["PRINCIPAL_SCOPE", "lacking", "needs", "permits"]
