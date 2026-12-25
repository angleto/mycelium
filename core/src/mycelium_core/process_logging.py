"""What a server process writes to its log, set in one place for all of them.

The API (which serves MCP too), the worker and the SdI inbound service call
:func:`configure` once, first thing in their start. Before it each had what its
libraries left: the worker a root handler at INFO, the API the one the MCP
library installs at INFO, the SdI service none.

At INFO ``httpx`` writes the address of every request, and an address can be a
credential: the Telegram Bot API takes the bot's token in the path, and a
webhook a person registers may hold its own secret there. Read in production on
2026-12-25: one line with the token for every message sent. So:

- the loggers of the HTTP clients speak from WARNING up, whatever the level of
  the process. ``httpcore`` is among them because at DEBUG it writes the
  headers of the answers;
- an address in any line keeps its scheme and its host and loses the rest, its
  user and password included. It is a rule on the shape of an address and not a
  search for secrets, because the secret in the path of a person's webhook looks
  like any other path. It reads the finished text, so the text of an exception
  and its traceback are covered (``httpx.HTTPStatusError`` quotes the address).
  The price is that a line naming a public address names only its host.

What it does not cover: a handler a library adds to its own logger after the
start; a secret written outside an address; a password holding an unescaped
``/``, ``?`` or ``#`` (``scheme://user:pa/ss@host``), where the address ends
early and the part before the sign stays; an address with a quote, an angle
bracket or a space in its path, which is cut only up to there; and the logs of
the proxies in front of the service, which write the address of the requests
that come in. That is why no address of ours carries a secret in its path.
"""

from __future__ import annotations

import logging
import re

#: The HTTP clients in use, ours and those of the libraries (``httpx2`` is the
#: one the model hub's client brings). Their children inherit the level.
_HTTP_CLIENTS = ("httpx", "httpcore", "httpx2", "httpcore2")

#: What follows the scheme: a user and a password (up to the last ``@``, which a
#: password may hold), the host, the rest. Anchored on ``://``, which none of
#: the runs before the path can hold, so a long line is read once.
_ADDRESS = re.compile(r"""://(?:[^\s/?#'"<>]*@)?([^\s/?#@'"<>]++)([/?#][^\s'"<>]*+)?""")


def without_paths(text: str) -> str:
    """``text`` with every address cut to its scheme and host. ``/...`` says
    that something followed."""
    return _ADDRESS.sub(lambda m: f"://{m[1]}/..." if m[2] else f"://{m[1]}", text)


class AddressFreeFormatter(logging.Formatter):
    """Formats as ``inner`` does, then cuts the addresses."""

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        return without_paths(self.inner.format(record))


def configure(level: str) -> None:
    """Set the log of this process. ``level`` is the setting ``log_level``; a
    name :mod:`logging` does not know stops the start.

    The root's handlers are replaced: the MCP library's draws a traceback from
    the exception itself, past any formatter. The handlers the ASGI server put
    on its own loggers stay, with their format, behind the same cut.

    For the start of a process, never for an import: the tests import the
    applications, and their capture is a handler of the root.
    """
    logging.basicConfig(level=level, force=True)
    for name in _HTTP_CLIENTS:
        logging.getLogger(name).setLevel(logging.WARNING)
    named = [x for x in logging.root.manager.loggerDict.values() if isinstance(x, logging.Logger)]
    for logger in (logging.root, *named):
        for handler in logger.handlers:
            if not isinstance(handler.formatter, AddressFreeFormatter):
                handler.setFormatter(AddressFreeFormatter(handler.formatter or logging.Formatter()))
