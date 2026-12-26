"""The bounds of the condition that lets a mistyped id or date through as the
parser said it (``mycelium_mcp.unexpected``, 2026-12-26). It goes away, and this
file with it, when ids and dates are read at the boundary (task 63ba9f36)."""

from __future__ import annotations

import datetime as dt
import itertools
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest

from mycelium_core.timewindow import split_due
from mycelium_mcp import unexpected


def _error(text: str) -> ValueError:
    try:
        uuid.UUID(text)
    except ValueError as error:
        return error
    raise AssertionError(text)


def test_only_a_string_of_the_call_vouches_for_the_sentence() -> None:
    mistyped = _error("z" * 32)  # a sentence that quotes the string
    said = unexpected._says_what_was_sent
    assert said(mistyped, {"task_id": "z" * 32})
    assert said(mistyped, {"arguments": {"ids": [{"id": "z" * 32}]}})
    assert not said(mistyped, {"task_id": "y" * 32})
    assert not said(mistyped, {})


@pytest.mark.parametrize(
    ("parse", "sent"),
    [
        (uuid.UUID, "zz-bad"),
        (dt.date.fromisoformat, "2026-01-05T25:00"),
        (dt.datetime.fromisoformat, "2026-01-05T25:00"),
        (split_due, " 2026-02-30 "),
    ],
)
def test_each_parser_the_tools_call_is_asked(parse: Callable[[str], object], sent: str) -> None:
    with pytest.raises(ValueError) as refused:
        parse(sent)
    assert unexpected._says_what_was_sent(refused.value, {"it": sent})


def test_a_subclass_or_an_error_raised_over_another_never_passes() -> None:
    sent = {"task_id": "zz-bad"}
    said = unexpected._says_what_was_sent
    assert said(_error("zz-bad"), sent)
    for link in ("__cause__", "__context__"):
        error = _error("zz-bad")
        setattr(error, link, RuntimeError("the database refused"))
        assert not said(error, sent)
    words = str(_error("zz-bad"))
    assert not said(UnicodeError(words), sent)
    assert not said(RuntimeError(words), sent)


def test_a_string_too_long_for_the_time_left_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[int] = []

    def parse(sent: str) -> object:
        read.append(len(sent))
        return uuid.UUID(sent)

    monkeypatch.setattr(unexpected, "_PARSERS", (parse,))
    long = "x" * int(2 * unexpected._READING_SECONDS / unexpected._SECONDS_A_CHARACTER)
    # The id beside it still is.
    assert unexpected._says_what_was_sent(_error("zz-bad"), {"body": long, "task_id": "zz-bad"})
    assert read == [len("zz-bad")]


def test_what_was_sent_is_read_for_a_bounded_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the call is made of: here numbers, which no parser is given.
    The clock is one that goes on by a millisecond each time it is read."""
    seen = itertools.count()

    class Numbers(list[int]):
        def __iter__(self) -> Iterator[int]:
            return itertools.islice(seen, 100_000)

    now = itertools.count()
    monkeypatch.setattr(unexpected, "time", SimpleNamespace(thread_time=lambda: next(now) / 1000))
    sent = {"numbers": Numbers(), "task_id": "zz-bad"}
    assert not unexpected._says_what_was_sent(_error("zz-bad"), sent)
    assert 0 < next(seen) <= unexpected._READING_SECONDS * 1000
