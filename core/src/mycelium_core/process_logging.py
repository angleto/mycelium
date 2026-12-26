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
  The price is that a line naming a public address names only its host;
- an error of the database is told in names: its class, the SQLSTATE, the
  constraint, the table and the column, and the statement with its literals
  taken out. Its own words are left out whole, because the server and the driver
  write the values into them (``DETAIL: Key (email)=(...)``, ``invalid input
  syntax for type uuid: "..."``) and SQLAlchemy adds the parameters: measured on
  2026-12-25, one failed sign-up put an email address and the hash of a password
  in the log. Hiding the parameters in the engine takes away only what
  SQLAlchemy adds. It is a rule on who composed the text, again not a search, so
  what it reads is the exception and not the line: the traceback, the errors it
  was raised from (the driver quotes an argument it cannot encode in a plain
  ``ValueError``), those of a group, an error passed as an argument of the line,
  and any copy of its text in the line or in the words of an error raised over
  it. It holds for whatever engine a process opens, and changes nothing of what
  a client is answered.

What it does not cover, of a database error: a copy of its text cut short, or
written when the exception is no longer at hand (none of our lines does either:
those that write a text kept from before, of the mail, the calendar and the
notifications, keep that of a network call); the text of an error raised over it
that quotes the value by itself; what Python prints past the log, from a thread,
a destructor or a line whose arguments do not fit it; the jobs that never call
:func:`configure`, the migrations first; and the log of PostgreSQL itself, which
writes the same DETAIL and is set where the server is.

Nor, of the rest: the words of any other exception; a handler a library adds to
its own logger after the start; a secret written outside an address; a password
holding an unescaped ``/``, ``?`` or ``#`` (``scheme://user:pa/ss@host``), where
the address ends early and the part before the sign stays; an address with a
quote, an angle bracket or a space in its path, which is cut only up to there;
and the logs of the proxies in front of the service, which write the address of
the requests that come in. That is why no address of ours carries a secret in
its path.
"""

from __future__ import annotations

import copy
import logging
import re
import sys
import traceback
from collections.abc import Iterable, Iterator, Mapping
from types import TracebackType

from asyncpg import InterfaceError, PostgresError
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.exc import PendingRollbackError, StatementError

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


#: The errors whose words are the database's or repeat them: the server's own and
#: the driver's for an argument (asyncpg gives both one class), the adapter's
#: around it, SQLAlchemy's around that, and the one a session raises after a
#: failed flush, which quotes the first and is not raised from it.
_OF_THE_DATABASE = (
    PostgresError,
    AsyncAdapt_asyncpg_dbapi.Error,
    StatementError,
    PendingRollbackError,
)

#: What a statement holds beside its names and its keywords. A quoted name comes
#: first and is kept; a literal with no end goes on to the end of the text.
_LITERAL = re.compile(
    r"""
      "(?:[^"]|"")*+"
    | --[^\n]*+ | /\*.*?(?:\*/|\Z)
    | \$((?:[A-Za-z_]\w*)?)\$.*?(?:\$\1\$|\Z)
    | \b[eE]'(?:[^'\\]|\\.|'')*+(?:'|\Z)
    | '(?:[^']|'')*+(?:'|\Z)
    | (?<![\w$.])\d[\w.]*+
    """,
    re.VERBOSE | re.DOTALL,
)

#: What a printed group of errors has in it. Python draws ten levels at most, each
#: indented by two more.
_GROUP = "+-+-"

#: A statement that inserts many rows repeats itself; its start says which it is.
_STATEMENT_CHARS = 2000


def without_literals(statement: str) -> str:
    """``statement`` with ``?`` for every literal and every comment."""
    return _LITERAL.sub(lambda m: m[0] if m[0].startswith('"') else "?", statement)


def _class_of(error: BaseException) -> str:
    kind = type(error)
    return f"{kind.__module__}.{kind.__qualname__}".removeprefix("builtins.")


def _in_names(error: BaseException) -> str:
    """What a database error is, without a word of its text."""
    said: list[str] = []
    # SQLAlchemy's holds the adapter's, which is raised from the driver's.
    inner: BaseException = getattr(error, "orig", None) or error
    driver = inner if isinstance(inner, PostgresError | InterfaceError) else inner.__cause__
    if isinstance(driver, PostgresError | InterfaceError):
        if driver is not error:
            said.append(_class_of(driver))
        if isinstance(driver, InterfaceError):  # how the driver was used, never with what
            said.append(str(driver))
        for name, field in (
            ("SQLSTATE", "sqlstate"),
            ("constraint", "constraint_name"),
            ("table", "table_name"),
            ("column", "column_name"),
            ("type", "data_type_name"),
            ("at character", "position"),
        ):
            if value := getattr(driver, field, None):
                said.append(f"{name} {value}")
    elif inner is not error:
        said.append(_class_of(inner))
    told = ", ".join(said) or "its text is left out"
    if statement := getattr(error, "statement", None):
        statement = without_literals(statement)
        cut = " ..." if len(statement) > _STATEMENT_CHARS else ""
        told += f"\n[SQL: {statement[:_STATEMENT_CHARS]}{cut}]"
    return told


def _errors_in(values: Iterable[object]) -> Iterator[BaseException]:
    """The exceptions among ``values``, in what they contain, and every one
    these were raised from or over."""
    left, seen = list(values), set[int]()
    while left:
        value = left.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, BaseException):
            yield value
            left += [value.args, value.__cause__, value.__context__, getattr(value, "orig", None)]
            if isinstance(value, BaseExceptionGroup):
                left += value.exceptions
        elif isinstance(value, Mapping):
            left += value.values()
        elif isinstance(value, list | tuple | set | frozenset):
            left += value


def _in_other_words(errors: Iterable[BaseException]) -> dict[int, tuple[BaseException, str]]:
    """By ``id``, those of ``errors`` whose text may hold a value, with what is
    said in its place: the database's, and beneath one those it was raised from,
    where the driver or a column's type refuses an argument by quoting it."""
    told: dict[int, tuple[BaseException, str]] = {}
    for error in errors:
        if not isinstance(error, _OF_THE_DATABASE):
            continue
        told[id(error)] = (error, _in_names(error))
        beneath = error.__cause__
        while beneath is not None and id(beneath) not in told:
            told[id(beneath)] = (beneath, _in_names(beneath))
            beneath = beneath.__cause__ or beneath.__context__
    return told


def _retold(text: str, told: Mapping[int, tuple[BaseException, str]]) -> str:
    """``text`` with every copy of the words of an error in ``told`` replaced: as
    they are, as a printed group indents them, as ``repr`` writes them."""
    copies: dict[str, str] = {}
    for error, names in told.values():
        if isinstance(error, _OF_THE_DATABASE):
            for words in (str(error), *(a for a in error.args if isinstance(a, str))):
                copies[words] = names
        else:  # with its class before it: alone it may be one common word
            copies[f"{_class_of(error)}: {error}"] = f"{_class_of(error)}: {names}"
    # The longest first: the text of an error holds that of the one inside it.
    for words in sorted(filter(None, copies), key=len, reverse=True):
        # The second ``repr`` is the one of a longer text that has both quotes.
        written = [words, repr(words)[1:-1], repr(f'"{words}')[2:-1]]
        if _GROUP in text:
            written += [words.replace("\n", f"\n{'  ' * n}| ") for n in range(1, 11)]
        for copied in written:
            text = text.replace(copied, copies[words])
    return text


def _traceback(
    kind: type[BaseException], error: BaseException, frames: TracebackType | None
) -> str:
    """What Python prints for ``error``, with the database's told in names."""
    tree = traceback.TracebackException(kind, error, frames, compact=True)
    told = _in_other_words(_errors_in([error]))
    left = [(tree, error)]
    while left:
        node, own = left.pop()
        if id(own) in told:
            words = f"{_class_of(own)}: {told[id(own)][1]}\n"
        else:
            words = _retold("".join(node.format_exception_only()), told)
        # ``format`` calls it on every error of the tree, before a group indents
        # it. On the instance, because the tree is not built of a subclass.
        vars(node)["format_exception_only"] = lambda *_, words=words, **__: [words]
        for link in ("__cause__", "__context__"):
            if (inner := getattr(node, link)) is not None:
                left.append((inner, getattr(own, link)))
        if node.exceptions and isinstance(own, BaseExceptionGroup):
            left += zip(node.exceptions, own.exceptions, strict=True)
    return "".join(tree.format()).rstrip("\n")


class ValueFreeFormatter(logging.Formatter):
    """Formats as ``inner`` does, with no address past its host and no value in
    an error of the database."""

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        told = record
        if record.exc_info and record.exc_info[0] is not None:
            # Drawn here and handed over as text, so neither ``inner`` nor a
            # handler that came first (the text is kept on the record) draws the
            # error itself. On a copy: the record goes on to the other handlers.
            told = copy.copy(record)
            told.exc_info, told.exc_text = None, _traceback(*record.exc_info)
        # The error being handled counts too: a library may have made text of it
        # already, as the ASGI server's start does with a whole traceback.
        errors = _errors_in([record.exc_info, record.msg, record.args, sys.exception()])
        return without_paths(_retold(self.inner.format(told), _in_other_words(errors)))


def _uncaught(
    kind: type[BaseException], error: BaseException, frames: TracebackType | None
) -> None:
    """The last words of a process that an error ends, which Python prints past
    the log."""
    print(without_paths(_traceback(kind, error, frames)), file=sys.stderr)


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
    sys.excepthook = _uncaught
    for name in _HTTP_CLIENTS:
        logging.getLogger(name).setLevel(logging.WARNING)
    named = [x for x in logging.root.manager.loggerDict.values() if isinstance(x, logging.Logger)]
    for logger in (logging.root, *named):
        for handler in logger.handlers:
            if not isinstance(handler.formatter, ValueFreeFormatter):
                handler.setFormatter(ValueFreeFormatter(handler.formatter or logging.Formatter()))
