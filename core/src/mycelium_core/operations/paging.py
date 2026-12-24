"""Keyset pages and caller-relative dates, shared by every operation that
lists (ADR-0068).

These were private helpers of the MCP server, so a list read over REST had
no cursor and no date filters. They live here now; the MCP server's
remaining hand-written list tools call the same functions.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.timewindow import resolve_tz, split_due


def encode_cursor(values: list[Any]) -> str:
    """Opaque keyset cursor: base64 of the last row's sort-key values."""
    enc = [
        v.isoformat() if isinstance(v, dt.datetime) else str(v) if isinstance(v, uuid.UUID) else v
        for v in values
    ]
    return base64.urlsafe_b64encode(json.dumps(enc, separators=(",", ":")).encode()).decode()


def decode_cursor(token: str) -> list[Any]:
    """The raw value list of a cursor. A malformed one is the caller's
    error, raised as ``ValueError`` for the caller to turn into its own."""
    try:
        out = json.loads(base64.urlsafe_b64decode(token.encode()))
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("invalid cursor") from exc
    if not isinstance(out, list):
        raise ValueError("invalid cursor")
    return out


def keyset(operation: str, cursor: str, *types: type) -> Any:
    """The values of a cursor a list gave, each as the type of its column
    (``int``, an instant with its offset, a ``uuid``). Anything else, a value
    of another list, a truncated copy, words, is refused with
    ``operation.invalid_argument``: decoded at each list by hand, the ones
    written before this raised whatever the cast did, a ``ValueError`` or a
    ``TypeError`` with no code for the caller to branch on."""
    try:
        raw = decode_cursor(cursor)
        if len(raw) != len(types):
            raise ValueError("another list's")
        return tuple(_CASTS[t](v) for t, v in zip(types, raw, strict=True))
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
        raise invalid(operation, "cursor: not one this list issued") from exc


def moment_and_id(operation: str, cursor: str | None) -> tuple[dt.datetime, uuid.UUID] | None:
    """Where a list ordered by an instant and then an id resumes, the key of
    most lists here; None from the start."""
    if not cursor:
        return None
    at, last = keyset(operation, cursor, dt.datetime, uuid.UUID)
    return at, last


def _instant(raw: Any) -> dt.datetime:
    at = dt.datetime.fromisoformat(raw)
    if at.tzinfo is None:
        raise ValueError("no offset")
    # Past the first or the last year in UTC the database refuses it.
    at.astimezone(dt.UTC)
    return at


def _whole(raw: Any) -> int:
    if type(raw) is not int or not -(2**31) <= raw < 2**31:
        raise ValueError("not a column's number")
    return raw


def _word(raw: Any) -> str:
    # The database holds no NUL and no half of a surrogate pair.
    if not isinstance(raw, str) or "\x00" in raw:
        raise TypeError("not a word")
    raw.encode()
    return raw


def _id(raw: Any) -> uuid.UUID:
    if not isinstance(raw, str):
        raise TypeError("not an id")
    return uuid.UUID(raw)


_CASTS: dict[type, Callable[[Any], Any]] = {
    dt.datetime: _instant,
    int: _whole,
    str: _word,
    uuid.UUID: _id,
}


def page(
    rows: list[Any], limit: int, key: Callable[[Any], list[Any]]
) -> tuple[list[Any], str | None, bool]:
    """``rows`` fetched as limit+1 -> ``(items, next_cursor, truncated)``.
    ``limit`` <= 0 means no paging."""
    truncated = limit > 0 and len(rows) > limit
    items = rows[:limit] if limit > 0 else rows
    next_cursor = encode_cursor(key(items[-1])) if (truncated and items) else None
    return items, next_cursor, truncated


def invalid(operation: str, detail: str) -> UnprocessableError:
    return UnprocessableError(
        MessageCode.OPERATION_INVALID_ARGUMENT, operation=operation, detail=detail
    )


async def caller_tz(session: AsyncSession, user_id: uuid.UUID) -> dt.tzinfo:
    """The caller's IANA timezone (UTC fallback), which a bare date means."""
    from mycelium_core.models.user import User

    return resolve_tz(await session.scalar(select(User.timezone).where(User.id == user_id)))


def to_instant(raw: str, tz: dt.tzinfo) -> dt.datetime:
    """An ISO instant keeps its instant (a naive one is read in ``tz``); a
    bare date is that day's start in ``tz``."""
    v = split_due(raw)
    if isinstance(v, dt.datetime):
        return v if v.tzinfo is not None else v.replace(tzinfo=tz)
    return dt.datetime.combine(v, dt.time(0, 0), tzinfo=tz)


__all__ = [
    "caller_tz",
    "decode_cursor",
    "encode_cursor",
    "invalid",
    "keyset",
    "moment_and_id",
    "page",
    "to_instant",
]
