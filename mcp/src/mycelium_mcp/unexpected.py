"""An error nobody handled inside an MCP call: what the client is told of it.

The library answers a call that raised with the text of the exception, and a
client of this surface is usually a model at a provider. Measured on 2026-12-26
over the real ``tools/call`` handler: a refused write reached the client as the
statement, its parameters and PostgreSQL's DETAIL, and nothing was logged. Here
it is told what REST tells for the same case (``mycelium_core.unhandled``): a
code and the identifier the error has in the log.

:func:`shielded` stands around the function each server hands to the library's
handlers, so it covers what the tool did and what the library does with its
result (it is drawn inside the same call), on every door: the gateway over HTTP,
the registry served tool by tool, and stdio, which is a bridge to the second.
The library wraps what a tool raised in its own ``ToolError``, the class of our
refusals too; they are told apart by where the error was raised, never by its
text.

What it does not cover: the library's answers to a message that is not a valid
call, which quote the message; the check of the credential before a server is
reached, where Starlette answers "Internal Server Error" and the API's own
handler logs the error under the identifier of the response's header; resources
and prompts, which neither server has (a test holds that: the library quotes the
error of one that fails).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Final

from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools import Tool
from mcp.server.lowlevel.server import request_ctx
from mcp.shared.exceptions import McpError, UrlElicitationRequiredError
from mcp.types import INTERNAL_ERROR, ErrorData

from mycelium_core.errors import DomainError
from mycelium_core.timewindow import split_due
from mycelium_core.unhandled import correlation_id, internal_error

_log = logging.getLogger(__name__)


class InternalFault(McpError):
    """An unexpected error, already logged and with its answer drawn. A tool
    call is answered with its text, the JSON envelope every refusal of this
    surface has; any other request with a JSON-RPC error that carries it."""

    def __init__(self, body: dict[str, str]) -> None:
        envelope = {"error": body}
        text = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        super().__init__(ErrorData(code=INTERNAL_ERROR, message=text, data=envelope))


#: The parsers a tool gives an id or a date of its arguments to.
_PARSERS: Final[tuple[Callable[[str], object], ...]] = (
    uuid.UUID,
    dt.date.fromisoformat,
    dt.datetime.fromisoformat,
    split_due,
)

#: How much of the event loop's time the strings of a failed call may take, in
#: seconds of this thread's CPU: a machine under load does not change an answer.
#: Each parse is charged beforehand with what its string costs: the slowest of the
#: four took 235 ms for 10 million characters on 2026-12-26.
_READING_SECONDS: Final = 0.05
_SECONDS_A_CHARACTER: Final = 2.5e-8


def _values_in(value: object) -> Iterator[object]:
    """``value`` and everything nested in it, each reached only when asked for:
    who stops early has not paid for the rest."""
    left: list[Iterator[object]] = [iter((value,))]
    while left:
        for value in left[-1]:
            yield value
            if isinstance(value, Mapping | list):
                left.append(iter(value.values() if isinstance(value, Mapping) else value))
                break
        else:
            left.pop()


def _says_what_was_sent(error: BaseException, arguments: Mapping[str, Any]) -> bool:
    """Whether ``error`` is a parser's refusal of a string of this very call: the
    same parser, given that string here, says the same sentence, so the caller
    could have written it alone.

    A mitigation of 2026-12-26. What it defers: ids and dates are parsed inside
    each tool instead of at the boundary, so a mistyped one, the commonest
    mistake of a model, is a ``ValueError`` like any other (task 63ba9f36: 304
    arguments of 199 tools). Told "internal error" the caller would not look at
    what it wrote. It goes away with that task, and its test with it."""
    if type(error) is not ValueError:
        return False
    if error.__cause__ is not None or error.__context__ is not None:
        return False  # raised over another error, it may repeat that one's words
    sentence, until = str(error), time.thread_time() + _READING_SECONDS
    for sent in _values_in(arguments):
        for parse in _PARSERS:
            left = until - time.thread_time()
            if left <= 0:
                return False
            if not isinstance(sent, str) or len(sent) * _SECONDS_A_CHARACTER > left:
                break  # not a string, or a long body: the id may be the next one
            try:
                parse(sent)
            except ValueError as own:
                if str(own) == sentence:
                    return True
    return False


def _raised_by_the_library(error: ToolError) -> bool:
    """Whether ``error`` is the library's wrapping of what a tool raised."""
    frames = error.__traceback__
    while frames is not None and frames.tb_next is not None:
        frames = frames.tb_next
    return frames is not None and frames.tb_frame.f_globals.get("__name__") == Tool.__module__


def _unexpected(error: Exception, arguments: Mapping[str, Any]) -> BaseException | None:
    """The error nobody handled that ``error`` is or wraps; None when it was
    raised for the caller to read: a domain error, a tool error of ours, the
    library's request to open an address, an answer drawn here already. Any
    other protocol error came from a server a tool was itself a client of."""
    raised: BaseException = error
    while isinstance(raised, ToolError) and _raised_by_the_library(raised):
        if raised.__cause__ is None:
            break
        raised = raised.__cause__
    if isinstance(raised, DomainError | ToolError | UrlElicitationRequiredError | InternalFault):
        return None
    return None if _says_what_was_sent(raised, arguments) else raised


@contextmanager
def shielded(where: str, arguments: Mapping[str, Any] | None = None) -> Iterator[None]:
    """Answer an unexpected error of the block with :class:`InternalFault`, and
    let every other one through as it is. ``where`` names the call in the log."""
    try:
        yield
    except Exception as error:
        unexpected = _unexpected(error, arguments or {})
        if unexpected is None:
            raise
        served = request_ctx.get(None)
        body = internal_error(
            unexpected,
            correlation_id=correlation_id(served.request if served else None),
            log=_log,
            where=where,
        )
        raise InternalFault(body) from error


__all__ = ["InternalFault", "shielded"]
